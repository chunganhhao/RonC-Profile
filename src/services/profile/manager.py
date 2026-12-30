from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import pathlib
import shutil
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ...core.config import (
    DATA_DIR,
    PROFILES_FILE,
    PendingDeleteEntry,
    PendingProfileDeleteError,
    PinnedStorageRoot,
    StorageIdentity,
    StorageVolumeUnmountedError,
    ensure_data_dir,
    find_pending_delete_entries,
    format_pending_delete_message,
    is_reserved_profile_name,
    is_valid_import_tx,
    require_data_dir_mounted,
    require_no_pending_delete,
    require_same_storage_root,
    storage_root_identity,
)
from ...core.logging import get_logger
from ...core.strings import get_string
from ...models.profile import (
    CANVAS_MODES,
    ENGINES,
    WEBRTC_MODES,
    Profile,
    normalize_backup_codes,
    normalize_tags,
    split_recovery_and_notes,
    valid_display_order,
    valid_timestamp,
)
from ...utils.totp import clean_totp_secret
from ...utils.validation import (
    normalize_start_url,
    valid_or_none,
    validate_locale,
    validate_profile_name,
    validate_timezone,
)
from ..browser import fingerprint as fp_service
from ..browser.launcher import ProfileBusyError
from ..browser.lease import (
    StoreLeaseTimeout,
    native_profile_guard,
    next_store_generation,
    profile_lease,
    read_lease_owner,
    store_lease,
)
from ..browser.lease import replace_file as _replace
from .transfer import export_to_zip, import_from_zip, read_profile_meta

_ORIG_IMPORT_FROM_ZIP = import_from_zip
_UNSET = object()

if TYPE_CHECKING:
    from ..warming.scheduler import WarmingSchedulerService

logger = get_logger("profile.manager")
_TIMESTAMP_LOCK_TIMEOUT = 2.0


class ProfileImportConflict(str):
    code = "profile_exists"

    def __new__(cls, name: str):
        result = super().__new__(cls, f"Profile '{name}' already exists")
        result.name = name
        return result


class ProfileImportBusy(str):
    def __new__(cls, name: str):
        result = super().__new__(
            cls, f"Stop the browser for '{name}' before importing this profile."
        )
        result.name = name
        return result


class ProfileExportUnavailable(str):
    pass


def profile_name_key(name: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


class ProfileStoreChangedError(RuntimeError):
    pass


def _engine_or_default(value: object) -> str:
    return value if value in ENGINES else "camoufox"


def _webrtc_or_default(value: object) -> str:
    return value if value in WEBRTC_MODES else "proxy"


def _canvas_or_default(value: object) -> str:
    return value if value in CANVAS_MODES else "auto"


def _restore_chrome_persona_file(
    profile_dir: pathlib.Path,
    prev_bytes: bytes | None,
    dir_existed: bool,
    *,
    pinned: PinnedStorageRoot | None = None,
    rel_dir: tuple[str, ...] | None = None,
) -> None:
    persona_path = profile_dir / fp_service.CHROME_PERSONA_FILE
    if pinned is not None and rel_dir is not None:
        if prev_bytes is None:
            with contextlib.suppress(OSError):
                pinned.unlink_file(rel_dir, fp_service.CHROME_PERSONA_FILE)
        else:
            with contextlib.suppress(OSError):
                if pinned.read_file_bytes(rel_dir, fp_service.CHROME_PERSONA_FILE) != prev_bytes:
                    pinned.write_file_atomic(rel_dir, fp_service.CHROME_PERSONA_FILE, prev_bytes)
        fp_service._summary_cache.pop(str(persona_path), None)
        if not dir_existed:
            pinned.rmdir_if_empty(rel_dir)
        return
    if prev_bytes is None:
        with contextlib.suppress(OSError):
            persona_path.unlink(missing_ok=True)
    else:
        with contextlib.suppress(OSError):
            persona_path.write_bytes(prev_bytes)
    fp_service._summary_cache.pop(str(persona_path), None)
    if not dir_existed:
        with contextlib.suppress(OSError):
            profile_dir.rmdir()


def _merge_extracted_no_follow(src_root: pathlib.Path, dst_root: pathlib.Path) -> None:
    """Merge extracted ZIP tree into staging without following destination symlinks."""
    if dst_root.is_symlink():
        raise ValueError("Refusing to merge into symlinked staging directory")
    dst_root.mkdir(parents=True, exist_ok=True)

    def _raise_walk_error(exc: OSError) -> None:
        raise exc

    for base, dirs, files in os.walk(src_root, followlinks=False, onerror=_raise_walk_error):
        rel = pathlib.Path(base).relative_to(src_root)
        target_dir = dst_root / rel
        if target_dir.is_symlink():
            raise ValueError("Refusing to traverse symlinked staging directory")
        target_dir.mkdir(parents=True, exist_ok=True)
        next_dirs: list[str] = []
        for dname in dirs:
            src_d = pathlib.Path(base) / dname
            dst_d = target_dir / dname
            if src_d.is_symlink():
                if dst_d.is_symlink() or dst_d.is_file():
                    dst_d.unlink()
                elif dst_d.is_dir():
                    raise ValueError(
                        f"Profile archive path conflicts with directory: {rel / dname}"
                    )
                os.symlink(os.readlink(src_d), dst_d)
                continue
            if dst_d.is_symlink():
                dst_d.unlink()
            elif dst_d.exists() and not dst_d.is_dir():
                raise ValueError(f"Profile archive directory conflicts with file: {rel / dname}")
            dst_d.mkdir(exist_ok=True)
            next_dirs.append(dname)
        dirs[:] = next_dirs
        for fname in files:
            src_f = pathlib.Path(base) / fname
            dst_f = target_dir / fname
            if dst_f.is_symlink() or dst_f.is_file():
                dst_f.unlink()
            elif dst_f.is_dir():
                raise ValueError(f"Profile archive file conflicts with directory: {rel / fname}")
            if src_f.is_symlink():
                os.symlink(os.readlink(src_f), dst_f)
            else:
                shutil.copy2(src_f, dst_f)


class ProfileManager:
    def __init__(self, warming_scheduler: WarmingSchedulerService | None = None) -> None:
        self._lock = threading.RLock()
        self._session_lock = threading.Lock()
        self._latest_session: dict[str, int] = {}
        self._stopped_session: dict[str, int] = {}
        self._latest_source_seq: dict[tuple[str, str], int] = {}
        self._claimed_source_seq: dict[tuple[str, str], int] = {}
        self._source_lease_owner: dict[tuple[str, str, int], tuple[str, str | None]] = {}
        self._source_instance_id: dict[tuple[str, str, int], str | None] = {}
        self._session_lease_owner: dict[str, tuple[int, str, str | None]] = {}
        self._session_instance_id: dict[str, tuple[int, str | None]] = {}
        self._profile_instance_id: dict[str, str] = {}
        self._persisted_session_gen: dict[str, int] = {}
        self._persisted_session_stopped: set[str] = set()
        self._max_persisted_gen = 0
        self._timestamp_deadline = threading.local()
        self._warming_scheduler = warming_scheduler
        self.profiles: dict[str, Profile] = {}
        self._import_tx: dict[str, str] = {}
        self._store_digest = None
        self._load_profiles()
        ensure_data_dir(DATA_DIR)

    @property
    def profiles_file(self) -> str:
        return PROFILES_FILE

    def _find_name_conflict(self, name: str, *, exclude: str | None = None) -> str | None:
        key = profile_name_key(name)
        return next(
            (
                existing
                for existing in self.profiles
                if existing != exclude and profile_name_key(existing) == key
            ),
            None,
        )

    def _data_path(self, name: str) -> str:
        return os.path.join(DATA_DIR, name)

    def _pin_storage_root(self, expected: StorageIdentity | None = None) -> StorageIdentity:
        require_data_dir_mounted(DATA_DIR)
        if expected is None:
            return storage_root_identity(DATA_DIR)
        return require_same_storage_root(DATA_DIR, expected)

    def _load_profiles(self) -> None:
        self._import_tx.clear()
        with self._session_lock:
            self._persisted_session_gen.clear()
            self._persisted_session_stopped.clear()
            self._profile_instance_id.clear()
            self._max_persisted_gen = 0
        if pathlib.Path(PROFILES_FILE).exists():
            try:
                loaded_gen: dict[str, int] = {}
                loaded_stopped: set[str] = set()
                loaded_instance: dict[str, str] = {}
                with pathlib.Path(PROFILES_FILE).open("rb") as f:
                    raw = f.read()
                    self._store_digest = hashlib.sha256(raw).hexdigest()
                    data = json.loads(raw)
                    for name, p_data in data.items():
                        if (
                            not validate_profile_name(name, allow_reserved=True)[0]
                            or p_data.get("name") != name
                        ):
                            logger.warning("Skipping profile with unsafe name: %r", name)
                            continue
                        try:
                            tags = normalize_tags(p_data.get("tags", []))
                        except ValueError:
                            tags = []  # A malformed optional field must not hide legacy profiles.
                        ext_ids = p_data.get("extension_ids")
                        clean_ext_ids = (
                            [str(x).strip() for x in ext_ids if isinstance(x, str) and x.strip()]
                            if isinstance(ext_ids, list)
                            else []
                        )
                        try:
                            backup_codes = (
                                normalize_backup_codes(p_data.get("backup_codes")) or None
                            )
                        except ValueError:
                            backup_codes = None
                        clean_data = {
                            "name": p_data.get("name"),
                            "proxy": p_data.get("proxy"),
                            "tunnel_id": (
                                p_data.get("tunnel_id").strip() or None
                                if isinstance(p_data.get("tunnel_id"), str)
                                else None
                            ),
                            "os_type": p_data.get(
                                "os_type",
                                p_data.get("config", {}).get("os", "windows"),
                            ),
                            "timezone": valid_or_none(p_data.get("timezone"), validate_timezone),
                            "locale": valid_or_none(p_data.get("locale"), validate_locale),
                            "engine": _engine_or_default(p_data.get("engine")),
                            "core_version": p_data.get("core_version")
                            if isinstance(p_data.get("core_version"), str)
                            else None,
                            "group": tags[0]
                            if tags
                            else (p_data.get("group") or "").strip() or None,
                            "tags": tags,
                            "extension_ids": clean_ext_ids,
                            "display_order": p_data.get("display_order")
                            if valid_display_order(p_data.get("display_order"))
                            else None,
                            "account_uid": (p_data.get("account_uid") or "").strip() or None,
                            "account_password": p_data.get("account_password") or None,
                            "two_fa_secret": clean_totp_secret(p_data.get("two_fa_secret")) or None,
                            "recovery_email": split_recovery_and_notes(
                                p_data.get("recovery_email"), p_data.get("notes")
                            )[0]
                            or None,
                            "backup_codes": backup_codes,
                            "notes": split_recovery_and_notes(
                                p_data.get("recovery_email"), p_data.get("notes")
                            )[1]
                            or None,
                            "start_url": normalize_start_url(p_data.get("start_url")) or None,
                            "webrtc_mode": _webrtc_or_default(p_data.get("webrtc_mode")),
                            "canvas_mode": _canvas_or_default(p_data.get("canvas_mode")),
                            "last_launched_at": valid_timestamp(p_data.get("last_launched_at")),
                            "last_stopped_at": valid_timestamp(p_data.get("last_stopped_at")),
                        }
                        self.profiles[name] = Profile(**clean_data)
                        tx_token = p_data.get("_import_tx")
                        if is_valid_import_tx(tx_token):
                            self._import_tx[name] = tx_token
                        inst_id = p_data.get("_instance_id")
                        if isinstance(inst_id, str) and inst_id.strip():
                            loaded_instance[name] = inst_id.strip()
                        gen = p_data.get("_session_gen")
                        if type(gen) is int and gen > 0:
                            loaded_gen[name] = gen
                            if p_data.get("_session_stopped") is True:
                                loaded_stopped.add(name)
                with self._session_lock:
                    self._persisted_session_gen.update(loaded_gen)
                    self._persisted_session_stopped.update(loaded_stopped)
                    self._profile_instance_id.update(loaded_instance)
                    self._max_persisted_gen = max(loaded_gen.values(), default=0)
                logger.info("Loaded %d profiles", len(self.profiles))
            except Exception as e:
                logger.exception("Error loading profiles: %s", e)

    def _check_store_current(self) -> None:
        path = pathlib.Path(PROFILES_FILE)
        current = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
        if current != self._store_digest:
            self.profiles.clear()
            self._import_tx.clear()
            self._store_digest = None
            self._load_profiles()
            raise ProfileStoreChangedError(
                "Profile metadata changed in another process; reload before retrying"
            )

    def _serialized_store_rows(self) -> dict[str, dict[str, Any]]:
        rows: dict[str, dict[str, Any]] = {}
        with self._session_lock:
            gens = dict(self._persisted_session_gen)
            stopped = set(self._persisted_session_stopped)
            instance_ids = dict(self._profile_instance_id)
        for name, profile in self.profiles.items():
            row = profile.to_dict()
            tx_token = self._import_tx.get(name)
            if tx_token:
                row["_import_tx"] = tx_token
            inst_id = instance_ids.get(name)
            if inst_id:
                row["_instance_id"] = inst_id
            session_gen = gens.get(name)
            if session_gen:
                row["_session_gen"] = session_gen
                if name in stopped:
                    row["_session_stopped"] = True
            rows[name] = row
        return rows

    def save_profiles(self, *, strict: bool = False) -> None:
        """Atomic write: write to a temp file then os.replace."""
        path = pathlib.Path(PROFILES_FILE)
        tmp = path.with_suffix(".json.tmp")
        try:
            with self._lock, store_lease(path):
                self._check_store_current()
                payload = json.dumps(self._serialized_store_rows(), indent=4)
                mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
                fd = os.open(
                    tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600
                )
                with os.fdopen(fd, "wb") as out:
                    out.write(payload.encode("utf-8"))
                    out.flush()
                    os.fsync(out.fileno())
                tmp.chmod(mode)
                _replace(tmp, path)
                self._store_digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            logger.debug("Profiles saved")
        except Exception as e:
            logger.exception("Error saving profiles: %s", e)
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            if strict or isinstance(e, ProfileStoreChangedError):
                raise

    def add_profile(
        self,
        name: str,
        proxy: str,
        os_type: str,
        timezone: str | None = None,
        locale: str | None = None,
        engine: str = "camoufox",
        *,
        tunnel_id: str | None = None,
        group: str | None = None,
        tags: list[str] | None = None,
        extension_ids: list[str] | None = None,
        display_order: int | None = None,
        account_uid: str | None = None,
        account_password: str | None = None,
        two_fa_secret: str | None = None,
        recovery_email: str | None = None,
        backup_codes: str | None = None,
        notes: str | None = None,
        start_url: str | None = None,
        webrtc_mode: str = "proxy",
        canvas_mode: str = "auto",
        initial_fingerprint: dict[str, Any] | None = None,
    ) -> bool:
        with self._lock, store_lease(PROFILES_FILE):
            self._check_store_current()
            valid, message = validate_profile_name(name)
            if not valid:
                raise ValueError(message)
            if self._find_name_conflict(name) is not None:
                return False
            try:
                clean_tags = normalize_tags(tags) if tags is not None else None
                clean_backup_codes = (
                    normalize_backup_codes(backup_codes) if backup_codes is not None else None
                )
            except ValueError:
                return False
            if not valid_display_order(display_order):
                return False
            if two_fa_secret and two_fa_secret.strip() and not clean_totp_secret(two_fa_secret):
                return False
            if start_url and start_url.strip() and not normalize_start_url(start_url):
                return False
            # Create directory before touching profiles.json so a mkdir failure
            # does not leave an entry with no data dir on disk.
            require_data_dir_mounted(DATA_DIR)
            try:
                ensure_data_dir(DATA_DIR)
            except StorageVolumeUnmountedError:
                raise
            except OSError as e:
                logger.warning("Could not create data dir for %s: %s", name, e)
                return False
            data_dir = self._data_path(name)
            require_no_pending_delete(
                data_dir, known_profiles=self.profiles.keys(), profiles_file=PROFILES_FILE
            )
            data_path = pathlib.Path(data_dir)
            clean_ext_ids = (
                [str(x).strip() for x in extension_ids if isinstance(x, str) and x.strip()]
                if isinstance(extension_ids, list)
                else []
            )
            originals = dict(self.profiles)
            previous = {k: replace(p) for k, p in originals.items()}
            with self._session_lock:
                previous_instance_id = dict(self._profile_instance_id)
            with PinnedStorageRoot(
                DATA_DIR,
                mount_check=require_data_dir_mounted,
                identity_fn=storage_root_identity,
            ) as add_pinned:
                add_pinned.clear_resolved_import_journals(
                    (name,), profiles_file=PROFILES_FILE, strict=True
                )
                try:
                    add_pinned.mkdir_child(name, mode=0o755)
                except StorageVolumeUnmountedError:
                    raise
                except FileExistsError:
                    return False
                except OSError as e:
                    logger.warning("Could not create data dir for %s: %s", name, e)
                    return False
                built_chrome: tuple[Any, dict[str, Any] | None] | None = None
                try:
                    if isinstance(initial_fingerprint, dict) and engine == "chrome":
                        built_chrome = fp_service._build_chrome_persona(
                            data_dir, initial_fingerprint, os_type=os_type
                        )
                        fp_service._write_chrome_persona(
                            data_dir, *built_chrome, pinned=add_pinned, rel_dir=(name,)
                        )
                    self.profiles[name] = Profile(
                        name=name,
                        proxy=proxy or None,
                        tunnel_id=(tunnel_id or "").strip() or None,
                        os_type=os_type,
                        timezone=timezone or None,
                        locale=locale or None,
                        engine=_engine_or_default(engine),
                        group=(clean_tags[0] if clean_tags else None)
                        if clean_tags is not None
                        else (group or "").strip() or None,
                        tags=clean_tags or [],
                        extension_ids=clean_ext_ids,
                        account_uid=(account_uid or "").strip() or None,
                        account_password=account_password or None,
                        two_fa_secret=clean_totp_secret(two_fa_secret) or None,
                        recovery_email=(recovery_email or "").strip() or None,
                        backup_codes=clean_backup_codes or None,
                        notes=(notes or "").strip() or None,
                        start_url=normalize_start_url(start_url) or None,
                        webrtc_mode=_webrtc_or_default(webrtc_mode),
                        canvas_mode=_canvas_or_default(canvas_mode),
                    )
                    with self._session_lock:
                        self._profile_instance_id[name] = uuid.uuid4().hex
                    if display_order is not None:
                        self._move_profile(name, display_order)
                    add_pinned.verify()
                    self.save_profiles(strict=True)
                except Exception as exc:
                    if not isinstance(exc, ProfileStoreChangedError):
                        for prof_name, original in originals.items():
                            original.__dict__.update(vars(previous[prof_name]))
                        self.profiles.clear()
                        self.profiles.update(originals)
                        with self._session_lock:
                            self._profile_instance_id.clear()
                            self._profile_instance_id.update(previous_instance_id)
                    if not isinstance(exc, StorageVolumeUnmountedError):
                        can_cleanup = True
                        try:
                            add_pinned.verify()
                        except StorageVolumeUnmountedError:
                            can_cleanup = False
                        if can_cleanup:
                            if built_chrome is not None:
                                _restore_chrome_persona_file(
                                    data_path,
                                    None,
                                    False,
                                    pinned=add_pinned,
                                    rel_dir=(name,),
                                )
                            else:
                                add_pinned.rmdir_if_empty((name,))
                    raise
                if isinstance(initial_fingerprint, dict) and engine == "camoufox":
                    with contextlib.suppress(Exception):
                        fp_service.save_fingerprint(
                            data_dir,
                            os_type,
                            initial_fingerprint,
                            pinned=add_pinned,
                            rel_dir=(name,),
                        )
            logger.info("Created profile: %s", name)
            return True

    @property
    def timestamp_lock_timeout(self) -> float:
        return _TIMESTAMP_LOCK_TIMEOUT

    @contextlib.contextmanager
    def timestamp_deadline(self, deadline: float):
        previous = getattr(self._timestamp_deadline, "value", None)
        self._timestamp_deadline.value = deadline
        try:
            yield
        finally:
            self._timestamp_deadline.value = previous

    def _resolve_wait_timeout(self, timeout: float | None) -> float:
        if timeout is not None:
            return max(0.0, timeout)
        active = getattr(self._timestamp_deadline, "value", None)
        if active is not None:
            return max(0.0, active - time.monotonic())
        return _TIMESTAMP_LOCK_TIMEOUT

    def current_lease_owner(self, name: str) -> str | None:
        return read_lease_owner(self._data_path(name))

    def _lease_owner_current(
        self,
        name: str,
        lease_owner: str | None,
        prior_lease_owner: str | None,
    ) -> bool:
        if lease_owner is None:
            return True
        current = read_lease_owner(self._data_path(name))
        return current in (lease_owner, prior_lease_owner)

    def _read_committed_profile_instance(self, name: str) -> tuple[bool, str | None]:
        path = pathlib.Path(PROFILES_FILE)
        if not path.exists():
            with self._session_lock:
                return name in self.profiles, self._profile_instance_id.get(name)
        raw: bytes | None = None
        for attempt in range(5):
            try:
                raw = path.read_bytes()
                break
            except FileNotFoundError:
                with self._session_lock:
                    return name in self.profiles, self._profile_instance_id.get(name)
            except PermissionError:
                if os.name != "nt" or attempt == 4:
                    raise
                time.sleep(0.002)
        assert raw is not None
        data = json.loads(raw)
        if not isinstance(data, dict) or name not in data or not isinstance(data[name], dict):
            return False, None
        inst = data[name].get("_instance_id")
        return True, inst.strip() if isinstance(inst, str) and inst.strip() else None

    def current_profile_instance_id(self, name: str) -> str | None:
        exists, inst = self._read_committed_profile_instance(name)
        if not exists:
            return f"missing:{uuid.uuid4().hex}"
        return inst

    def _profile_instance_current(self, name: str, expected: str | None) -> bool:
        exists, current = self._read_committed_profile_instance(name)
        return exists and current == expected

    def _clear_released_session_state(
        self,
        name: str,
        *,
        previous_persisted_gen: int = 0,
    ) -> None:
        """Invalidate stale in-process session callbacks for a released profile name."""
        with self._session_lock:
            prev_latest = max(
                self._latest_session.get(name, 0),
                previous_persisted_gen,
                self._stopped_session.get(name, 0),
            )
            if prev_latest > 0:
                self._latest_session[name] = prev_latest + 1
            self._stopped_session.pop(name, None)
            self._session_lease_owner.pop(name, None)
            self._session_instance_id.pop(name, None)
            for key, seq in list(self._latest_source_seq.items()):
                if key[0] == name and seq > self._claimed_source_seq.get(key, 0):
                    self._claimed_source_seq[key] = seq
            for owner_key in [k for k in self._source_lease_owner if k[0] == name]:
                del self._source_lease_owner[owner_key]
            for inst_key in [k for k in self._source_instance_id if k[0] == name]:
                del self._source_instance_id[inst_key]

    def note_launcher_session(
        self,
        name: str,
        *,
        source_id: str,
        source_seq: int,
        lease_owner: str | None = None,
        prior_lease_owner: str | None = None,
        profile_instance_id: Any = _UNSET,
    ) -> None:
        """Record latest launcher session order in RAM without any file I/O."""
        with self._session_lock:
            key = (name, source_id)
            if source_seq > self._latest_source_seq.get(key, 0):
                self._latest_source_seq[key] = source_seq
            if lease_owner is not None:
                stale = [
                    k
                    for k in self._source_lease_owner
                    if k[0] == name and k[1] == source_id and k[2] < source_seq
                ]
                for k in stale:
                    del self._source_lease_owner[k]
                self._source_lease_owner[(name, source_id, source_seq)] = (
                    lease_owner,
                    prior_lease_owner,
                )
            if profile_instance_id is not _UNSET:
                stale_inst = [
                    k
                    for k in self._source_instance_id
                    if k[0] == name and k[1] == source_id and k[2] < source_seq
                ]
                for k in stale_inst:
                    del self._source_instance_id[k]
                self._source_instance_id[(name, source_id, source_seq)] = profile_instance_id

    def claim_timestamp_session(
        self,
        name: str,
        *,
        source_id: str | None = None,
        source_seq: int | None = None,
    ) -> int:
        """Allocate a strictly increasing per-run token for launch/stop store writes."""
        owner_binding: tuple[str, str | None] | None = None
        instance_binding: Any = _UNSET
        with self._session_lock:
            if source_id is not None and source_seq is not None:
                key = (name, source_id)
                if source_seq < self._latest_source_seq.get(key, 0):
                    return 0
                if source_seq <= self._claimed_source_seq.get(key, 0):
                    return 0
                owner_binding = self._source_lease_owner.get((name, source_id, source_seq))
                instance_binding = self._source_instance_id.get(
                    (name, source_id, source_seq), _UNSET
                )
            floor = max(
                self._latest_session.get(name, 0),
                self._persisted_session_gen.get(name, 0),
                self._max_persisted_gen,
            )

        if owner_binding is not None and not self._lease_owner_current(name, *owner_binding):
            return 0
        if instance_binding is not _UNSET and not self._profile_instance_current(
            name, instance_binding
        ):
            return 0
        wait_timeout = self._resolve_wait_timeout(None)
        token = next_store_generation(PROFILES_FILE, minimum=floor, timeout=wait_timeout)
        if owner_binding is not None and not self._lease_owner_current(name, *owner_binding):
            return 0
        if instance_binding is not _UNSET and not self._profile_instance_current(
            name, instance_binding
        ):
            return 0

        with self._session_lock:
            if source_id is not None and source_seq is not None:
                key = (name, source_id)
                if source_seq < self._latest_source_seq.get(key, 0):
                    return 0
                if source_seq <= self._claimed_source_seq.get(key, 0):
                    return 0
                if source_seq > self._latest_source_seq.get(key, 0):
                    self._latest_source_seq[key] = source_seq
                self._claimed_source_seq[key] = source_seq
                self._source_lease_owner.pop((name, source_id, source_seq), None)
                self._source_instance_id.pop((name, source_id, source_seq), None)
            if token > self._latest_session.get(name, 0):
                self._latest_session[name] = token
            if owner_binding is not None:
                self._session_lease_owner[name] = (token, owner_binding[0], owner_binding[1])
            else:
                self._session_lease_owner.pop(name, None)
            if instance_binding is not _UNSET:
                self._session_instance_id[name] = (token, instance_binding)
            else:
                self._session_instance_id.pop(name, None)
            return token

    def record_launch(
        self,
        name: str,
        timestamp: float | None = None,
        *,
        session_id: int | None = None,
    ) -> bool:
        """Persist the latest launch timestamp without disturbing other profile fields."""
        return self._record_timestamp(name, "last_launched_at", timestamp, session_id=session_id)

    def record_stop(
        self,
        name: str,
        timestamp: float | None = None,
        *,
        launched_at: float | None = None,
        session_id: int | None = None,
    ) -> bool:
        """Persist the latest stop timestamp without disturbing other profile fields."""
        return self._record_timestamp(
            name,
            "last_stopped_at",
            timestamp,
            min_launch_at=launched_at,
            session_id=session_id,
        )

    def _record_timestamp(
        self,
        name: str,
        field: str,
        timestamp: float | None = None,
        *,
        min_launch_at: float | None = None,
        session_id: int | None = None,
        timeout: float | None = None,
    ) -> bool:
        ts = time.time() if timestamp is None else valid_timestamp(timestamp)
        if ts is None:
            return False
        bound_launch = valid_timestamp(min_launch_at)
        owner_binding: tuple[int, str, str | None] | None = None
        expected_instance_id: Any = _UNSET
        if session_id is not None:
            if session_id <= 0:
                return False
            with self._session_lock:
                latest = max(
                    self._latest_session.get(name, 0),
                    self._persisted_session_gen.get(name, 0),
                )
                if session_id < latest:
                    return False
                entry = self._session_lease_owner.get(name)
                if entry is not None and entry[0] == session_id:
                    owner_binding = entry
                inst_entry = self._session_instance_id.get(name)
                if inst_entry is not None and inst_entry[0] == session_id:
                    expected_instance_id = inst_entry[1]
            if owner_binding is not None and not self._lease_owner_current(
                name, owner_binding[1], owner_binding[2]
            ):
                return False
        wait_timeout = self._resolve_wait_timeout(timeout)
        deadline = time.monotonic() + max(0.0, wait_timeout)
        for attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._lock.acquire(timeout=remaining):
                raise StoreLeaseTimeout(f"Timed out waiting for profile manager lock for {name}")
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StoreLeaseTimeout(f"Timed out waiting for profile store lease for {name}")
                with store_lease(PROFILES_FILE, timeout=remaining):
                    self._check_store_current()
                    if (
                        session_id is not None
                        and owner_binding is not None
                        and not self._lease_owner_current(name, owner_binding[1], owner_binding[2])
                    ):
                        return False
                    profile = self.profiles.get(name)
                    if profile is None:
                        return False
                    if expected_instance_id is not _UNSET:
                        with self._session_lock:
                            current_inst = self._profile_instance_id.get(name)
                        if current_inst != expected_instance_id:
                            return False
                    cur_launched = valid_timestamp(profile.last_launched_at)
                    cur_stopped = valid_timestamp(profile.last_stopped_at)
                    prev_launched = profile.last_launched_at
                    prev_stopped = profile.last_stopped_at
                    with self._session_lock:
                        prev_gen = self._persisted_session_gen.get(name)
                        prev_stopped_flag = name in self._persisted_session_stopped
                    if session_id is not None:
                        with self._session_lock:
                            persisted_gen = self._persisted_session_gen.get(name, 0)
                            latest = max(self._latest_session.get(name, 0), persisted_gen)
                            if session_id < latest:
                                return False
                            already_stopped = self._stopped_session.get(name) == session_id or (
                                persisted_gen == session_id
                                and name in self._persisted_session_stopped
                            )
                            if field == "last_launched_at" and already_stopped:
                                return False
                            if field == "last_stopped_at" and already_stopped:
                                return False
                            if session_id > self._latest_session.get(name, 0):
                                self._latest_session[name] = session_id
                            self._persisted_session_gen[name] = session_id
                            if session_id > self._max_persisted_gen:
                                self._max_persisted_gen = session_id
                            if field == "last_stopped_at":
                                self._persisted_session_stopped.add(name)
                            elif persisted_gen != session_id:
                                self._persisted_session_stopped.discard(name)
                        if field == "last_launched_at":
                            if cur_stopped is not None and cur_stopped >= ts:
                                profile.last_stopped_at = None
                        elif field == "last_stopped_at" and bound_launch is not None:
                            profile.last_launched_at = bound_launch
                    else:
                        if field == "last_launched_at":
                            if cur_launched is not None and ts <= cur_launched:
                                return False
                        elif field == "last_stopped_at" and bound_launch is not None:
                            if cur_launched is not None and cur_launched > bound_launch:
                                return False
                            if cur_launched is None or cur_launched < bound_launch:
                                profile.last_launched_at = bound_launch
                    setattr(profile, field, ts)
                    try:
                        self.save_profiles(strict=True)
                    except Exception as exc:
                        if not isinstance(exc, ProfileStoreChangedError):
                            profile.last_launched_at = prev_launched
                            profile.last_stopped_at = prev_stopped
                            with self._session_lock:
                                if prev_gen is None:
                                    self._persisted_session_gen.pop(name, None)
                                else:
                                    self._persisted_session_gen[name] = prev_gen
                                if prev_stopped_flag:
                                    self._persisted_session_stopped.add(name)
                                else:
                                    self._persisted_session_stopped.discard(name)
                        raise
                    if session_id is not None and field == "last_stopped_at":
                        with self._session_lock:
                            self._stopped_session[name] = session_id
                    return True
            except ProfileStoreChangedError:
                if attempt == 1:
                    raise
            finally:
                self._lock.release()
        return False

    def patch_profile(self, original_name: str, **changes: Any) -> bool:
        """Resolve omitted base fields and commit under the same locks."""
        with self._lock, store_lease(PROFILES_FILE):
            self._check_store_current()
            current = self.profiles.get(original_name)
            if current is None:
                return False
            return self.update_profile(
                original_name,
                changes.pop("name", original_name),
                changes.pop("proxy", current.proxy) or "",
                changes.pop("os_type", current.os_type),
                changes.pop("timezone", current.timezone),
                changes.pop("locale", current.locale),
                **changes,
            )

    def update_profile(
        self,
        original_name: str,
        new_name: str,
        new_proxy: str,
        new_os: str,
        new_timezone: str | None = None,
        new_locale: str | None = None,
        *,
        tunnel_id: Any = ...,
        group: str | None = None,
        tags: list[str] | None = None,
        extension_ids: list[str] | None = None,
        display_order: int | None = None,
        account_uid: str | None = None,
        account_password: str | None = None,
        two_fa_secret: str | None = None,
        recovery_email: str | None = None,
        backup_codes: str | None = None,
        notes: str | None = None,
        start_url: str | None = None,
        webrtc_mode: str | None = None,
        canvas_mode: str | None = None,
        initial_fingerprint: dict[str, Any] | None = None,
    ) -> bool:
        """Replace every field; a None/empty timezone or locale means automatic."""
        with (
            self._lock,
            store_lease(PROFILES_FILE),
            (
                profile_lease(self._data_path(original_name))
                if new_name != original_name
                or initial_fingerprint is not None
                or (
                    self.profiles.get(original_name)
                    and new_os != self.profiles[original_name].os_type
                )
                else contextlib.nullcontext()
            ),
        ):
            self._check_store_current()
            if original_name not in self.profiles:
                return False
            try:
                clean_tags = normalize_tags(tags) if tags is not None else None
                clean_backup_codes = (
                    normalize_backup_codes(backup_codes) if backup_codes is not None else None
                )
                current = self.profiles[original_name]
                if tags is None and group is not None and group.strip() != (current.group or ""):
                    clean_tags = normalize_tags(
                        ([group] if group.strip() else []) + current.effective_tags[1:]
                    )
            except ValueError:
                return False
            if not valid_display_order(display_order):
                return False
            if two_fa_secret and two_fa_secret.strip() and not clean_totp_secret(two_fa_secret):
                return False
            if start_url and start_url.strip() and not normalize_start_url(start_url):
                return False

            if new_name != original_name:
                if is_reserved_profile_name(new_name):
                    raise ValueError(get_string("validation_reserved_name", name=new_name))
                if self._find_name_conflict(new_name, exclude=original_name) is not None:
                    return False

            touches_data = (
                new_name != original_name
                or isinstance(initial_fingerprint, dict)
                or new_os != current.os_type
            )
            if touches_data and current.engine == "camoufox":
                from ..browser import cores as cores_mod

                cores_mod.require_not_pending_camoufox_migration(
                    pathlib.Path(self._data_path(original_name)),
                    current.core_version,
                    action="rename or modify hardware/OS",
                )
            with contextlib.ExitStack() as pin_stack:
                pinned: PinnedStorageRoot | None = None
                known_names = tuple(self.profiles.keys())
                if touches_data:
                    require_data_dir_mounted(DATA_DIR)
                    if pathlib.Path(DATA_DIR).is_dir():
                        pinned = pin_stack.enter_context(
                            PinnedStorageRoot(
                                DATA_DIR,
                                mount_check=require_data_dir_mounted,
                                identity_fn=storage_root_identity,
                            )
                        )
                    require_no_pending_delete(
                        self._data_path(original_name),
                        known_profiles=known_names,
                        profiles_file=PROFILES_FILE,
                    )
                    if new_name != original_name:
                        require_no_pending_delete(
                            self._data_path(new_name),
                            known_profiles=known_names,
                            profiles_file=PROFILES_FILE,
                        )
                    if pinned is not None:
                        pinned.clear_resolved_import_journals(
                            (original_name, new_name),
                            profiles_file=PROFILES_FILE,
                            strict=True,
                        )

                orig_dir = pathlib.Path(self._data_path(original_name))
                orig_dir_existed = (
                    pinned.exists(original_name) if pinned is not None else orig_dir.exists()
                )
                built_chrome: tuple[Any, dict[str, Any] | None] | None = None
                prev_persona_bytes: bytes | None = None
                if isinstance(initial_fingerprint, dict) and current.engine == "chrome":
                    built_chrome = fp_service._build_chrome_persona(
                        str(orig_dir),
                        initial_fingerprint,
                        os_type=new_os,
                        core_version=getattr(current, "core_version", None),
                    )
                    if pinned is not None:
                        prev_persona_bytes = pinned.read_file_bytes(
                            (original_name,), fp_service.CHROME_PERSONA_FILE
                        )
                    else:
                        orig_persona_file = orig_dir / fp_service.CHROME_PERSONA_FILE
                        if orig_persona_file.is_file():
                            prev_persona_bytes = orig_persona_file.read_bytes()

                originals = dict(self.profiles)
                previous = {name: replace(p) for name, p in originals.items()}
                previous_tx = dict(self._import_tx)
                with self._session_lock:
                    previous_gen = dict(self._persisted_session_gen)
                    previous_stopped = set(self._persisted_session_stopped)
                    previous_instance_id = dict(self._profile_instance_id)
                renamed_dir = False
                rename_journal: str | None = None
                # Record durable rename journal before moving data so an offline
                # rollback fences both names on remount instead of treating data as empty.
                if new_name != original_name:
                    old_dir = pathlib.Path(self._data_path(original_name))
                    new_dir = pathlib.Path(self._data_path(new_name))
                    has_old = (
                        pinned.exists(original_name) if pinned is not None else old_dir.exists()
                    )
                    has_new = (
                        pinned.exists_or_symlink(new_name)
                        if pinned is not None
                        else os.path.lexists(new_dir)
                    )
                    if has_new:
                        # Case-only or normalization-only renames may resolve to the
                        # same entry; never take over an unrelated data directory.
                        same = False
                        if has_old:
                            if pinned is not None:
                                same = pinned.same_entry(original_name, new_name)
                            else:
                                with contextlib.suppress(OSError):
                                    same = old_dir.samefile(new_dir)
                        if not same:
                            logger.warning(
                                "Cannot rename %s -> %s: target data dir already exists",
                                original_name,
                                new_name,
                            )
                            return False
                    if has_old:
                        try:
                            if pinned is not None:
                                rename_journal = pinned.record_pending_rename(
                                    original_name, new_name
                                )
                                pinned.rename_child(original_name, new_name)
                            else:
                                old_dir.rename(new_dir)
                            renamed_dir = True
                        except StorageVolumeUnmountedError:
                            if pinned is not None and rename_journal is not None:
                                pinned.clear_pending_rename(rename_journal)
                            raise
                        except OSError as e:
                            if pinned is not None and rename_journal is not None:
                                pinned.clear_pending_rename(rename_journal)
                            logger.warning("Could not rename data dir for %s: %s", original_name, e)
                            return False

                profile = self.profiles[original_name]
                old_os = profile.os_type
                profile.name = new_name
                profile.proxy = new_proxy or None
                if tunnel_id is not ...:
                    profile.tunnel_id = (
                        tunnel_id.strip() or None if isinstance(tunnel_id, str) else None
                    )
                profile.os_type = new_os
                profile.timezone = new_timezone or None
                profile.locale = new_locale or None
                if clean_tags is not None:
                    profile.tags = clean_tags
                    profile.group = clean_tags[0] if clean_tags else None
                if extension_ids is not None:
                    profile.extension_ids = [
                        str(x).strip() for x in extension_ids if isinstance(x, str) and x.strip()
                    ]
                if account_uid is not None:
                    profile.account_uid = account_uid.strip() or None
                if account_password is not None:
                    profile.account_password = account_password or None
                if two_fa_secret is not None:
                    profile.two_fa_secret = clean_totp_secret(two_fa_secret) or None
                if recovery_email is not None or notes is not None:
                    # Materialize any legacy recovery mail still embedded in notes first.
                    eff_rec, eff_notes = split_recovery_and_notes(
                        profile.recovery_email, profile.notes
                    )
                    profile.recovery_email = eff_rec or None
                    profile.notes = eff_notes or None
                if recovery_email is not None:
                    profile.recovery_email = recovery_email.strip() or None
                if backup_codes is not None:
                    profile.backup_codes = clean_backup_codes or None
                if notes is not None:
                    profile.notes = notes.strip() or None
                if start_url is not None:
                    profile.start_url = normalize_start_url(start_url) or None
                if webrtc_mode is not None:
                    profile.webrtc_mode = _webrtc_or_default(webrtc_mode)
                if canvas_mode is not None:
                    profile.canvas_mode = _canvas_or_default(canvas_mode)

                if new_name != original_name:
                    # Name edits must not change the legacy insertion-based row ID.
                    renamed = {
                        new_name if key == original_name else key: value
                        for key, value in self.profiles.items()
                    }
                    self.profiles.clear()
                    self.profiles.update(renamed)
                    if original_name in self._import_tx:
                        self._import_tx[new_name] = self._import_tx.pop(original_name)
                    with self._session_lock:
                        self._profile_instance_id.pop(original_name, None)
                        self._profile_instance_id[new_name] = uuid.uuid4().hex
                        if original_name in self._persisted_session_gen:
                            self._persisted_session_gen[new_name] = self._persisted_session_gen.pop(
                                original_name
                            )
                        if original_name in self._persisted_session_stopped:
                            self._persisted_session_stopped.discard(original_name)
                            self._persisted_session_stopped.add(new_name)

                if display_order is not None:
                    self._move_profile(new_name, display_order)
                target_dir = self._data_path(new_name)
                target_existed_before = (
                    orig_dir_existed
                    if renamed_dir
                    else (
                        pinned.exists(new_name)
                        if pinned is not None
                        else pathlib.Path(target_dir).exists()
                    )
                )
                try:
                    if built_chrome is not None:
                        fp_service._write_chrome_persona(
                            target_dir, *built_chrome, pinned=pinned, rel_dir=(new_name,)
                        )
                    if pinned is not None:
                        pinned.verify()
                    with (
                        self._warming_scheduler.retarget_profile(original_name, new_name)
                        if self._warming_scheduler is not None and new_name != original_name
                        else contextlib.nullcontext()
                    ):
                        if pinned is not None:
                            pinned.verify()
                        self.save_profiles(strict=True)
                except Exception as exc:
                    if not isinstance(exc, ProfileStoreChangedError):
                        for name, original in originals.items():
                            original.__dict__.update(vars(previous[name]))
                        self.profiles.clear()
                        self.profiles.update(originals)
                        self._import_tx.clear()
                        self._import_tx.update(previous_tx)
                        with self._session_lock:
                            self._persisted_session_gen.clear()
                            self._persisted_session_gen.update(previous_gen)
                            self._persisted_session_stopped.clear()
                            self._persisted_session_stopped.update(previous_stopped)
                            self._profile_instance_id.clear()
                            self._profile_instance_id.update(previous_instance_id)
                    if renamed_dir:
                        try:
                            if pinned is not None:
                                pinned.rename_child(new_name, original_name)
                                pinned.clear_pending_rename(rename_journal)
                            else:
                                new_dir.rename(old_dir)
                        except StorageVolumeUnmountedError as rollback:
                            raise StorageVolumeUnmountedError(
                                rollback.errno or errno.ENODEV,
                                f"Profile save failed; storage changed before restoring data "
                                f"directory {new_dir} to {old_dir}",
                                str(new_dir),
                            ) from rollback
                        except OSError as rollback:
                            raise OSError(
                                f"Profile save failed; could not restore data directory {new_dir} to {old_dir}"
                            ) from rollback
                    if built_chrome is not None and not isinstance(
                        exc, StorageVolumeUnmountedError
                    ):
                        can_restore = True
                        if pinned is not None:
                            try:
                                pinned.verify()
                            except StorageVolumeUnmountedError:
                                can_restore = False
                        if can_restore:
                            restore_name = original_name if renamed_dir else new_name
                            _restore_chrome_persona_file(
                                old_dir if renamed_dir else pathlib.Path(target_dir),
                                prev_persona_bytes,
                                target_existed_before,
                                pinned=pinned,
                                rel_dir=(restore_name,),
                            )
                    raise
                if pinned is not None and rename_journal is not None:
                    pinned.clear_pending_rename(rename_journal)
                if new_name != original_name:
                    self._clear_released_session_state(
                        original_name,
                        previous_persisted_gen=previous_gen.get(original_name, 0),
                    )

                # A failed metadata commit must not reset or replace browser identity.
                if isinstance(initial_fingerprint, dict) and profile.engine == "camoufox":
                    with contextlib.suppress(Exception):
                        fp_service.save_fingerprint(
                            target_dir,
                            new_os,
                            initial_fingerprint,
                            pinned=pinned,
                            rel_dir=(new_name,),
                        )
                elif built_chrome is None and new_os != old_os:
                    with contextlib.suppress(Exception):
                        fp_service.reset(
                            target_dir,
                            pinned=pinned,
                            rel_dir=(new_name,),
                            profiles_file=PROFILES_FILE,
                        )
            logger.info("Updated profile: %s -> %s", original_name, new_name)
            return True

    def delete_profile(self, name: str) -> bool:
        with self._lock, store_lease(PROFILES_FILE), profile_lease(self._data_path(name)):
            self._check_store_current()
            if name not in self.profiles:
                return False
            known_names = tuple(self.profiles.keys())
            with PinnedStorageRoot(
                DATA_DIR,
                mount_check=require_data_dir_mounted,
                identity_fn=storage_root_identity,
            ) as pinned:
                target_dir = pathlib.Path(self._data_path(name))
                pending = find_pending_delete_entries(
                    target_dir.parent,
                    target_dir.name,
                    known_profiles=known_names,
                    profiles_file=PROFILES_FILE,
                )
                staged_entry: PendingDeleteEntry | None = None
                staged_by_this_call = False
                if pinned.exists_or_symlink(name):
                    if pending:
                        raise PendingProfileDeleteError(
                            errno.EBUSY,
                            format_pending_delete_message(name, target_dir, pending),
                            str(pending[0].path),
                        )
                    # Stage inside the verified internal namespace via dir_fd so a
                    # volume swap never writes onto a replacement disk and a failed
                    # commit restores the directory cleanly.
                    pinned.clear_resolved_import_journals(
                        (name,), profiles_file=PROFILES_FILE, strict=True
                    )
                    staged_entry = pinned.stage_profile_for_delete(name)
                    staged_by_this_call = True
                else:
                    pinned.verify()
                    if any(not entry.verified for entry in pending) or len(pending) > 1:
                        raise PendingProfileDeleteError(
                            errno.EBUSY,
                            format_pending_delete_message(name, target_dir, pending),
                            str(pending[0].path),
                        )
                    pinned.clear_resolved_import_journals(
                        (name,), profiles_file=PROFILES_FILE, strict=True
                    )
                    if len(pending) == 1:
                        # Finish a verified interrupted pre-commit delete cleanly on retry.
                        staged_entry = pending[0]
                previous = self.profiles.copy()
                previous_tx = dict(self._import_tx)
                with self._session_lock:
                    previous_gen = dict(self._persisted_session_gen)
                    previous_stopped = set(self._persisted_session_stopped)
                    previous_instance_id = dict(self._profile_instance_id)
                previous_orders: list[tuple[Profile, int | None]] = []
                del self.profiles[name]
                self._import_tx.pop(name, None)
                with self._session_lock:
                    self._persisted_session_gen.pop(name, None)
                    self._persisted_session_stopped.discard(name)
                    self._profile_instance_id.pop(name, None)
                try:
                    if any(p.display_order is not None for p in self.profiles.values()):
                        for index, profile in enumerate(self._ordered_profiles(), 1):
                            previous_orders.append((profile, profile.display_order))
                            profile.display_order = index
                    pinned.verify()
                    self.save_profiles(strict=True)
                except Exception as exc:
                    if not isinstance(exc, ProfileStoreChangedError):
                        for profile, order in previous_orders:
                            profile.display_order = order
                        self.profiles.clear()
                        self.profiles.update(previous)
                        self._import_tx.clear()
                        self._import_tx.update(previous_tx)
                        with self._session_lock:
                            self._persisted_session_gen.clear()
                            self._persisted_session_gen.update(previous_gen)
                            self._persisted_session_stopped.clear()
                            self._persisted_session_stopped.update(previous_stopped)
                            self._profile_instance_id.clear()
                            self._profile_instance_id.update(previous_instance_id)
                    if staged_entry is not None and staged_by_this_call:
                        try:
                            pinned.restore_staged_delete(staged_entry, name)
                        except OSError as rollback:
                            offline_exc = (
                                exc
                                if isinstance(exc, StorageVolumeUnmountedError)
                                else (
                                    rollback
                                    if isinstance(rollback, StorageVolumeUnmountedError)
                                    else None
                                )
                            )
                            if offline_exc is None:
                                try:
                                    pinned.verify()
                                except StorageVolumeUnmountedError as mount_exc:
                                    offline_exc = mount_exc
                            msg = (
                                f"Profile delete aborted; original metadata preserved and data "
                                f"staged at '{staged_entry.path}'"
                            )
                            if offline_exc is not None:
                                raise StorageVolumeUnmountedError(
                                    offline_exc.errno or errno.ENODEV,
                                    msg,
                                    str(staged_entry.path),
                                ) from rollback
                            raise OSError(
                                rollback.errno or errno.EIO, msg, str(staged_entry.path)
                            ) from rollback
                    raise
                self._clear_released_session_state(
                    name,
                    previous_persisted_gen=previous_gen.get(name, 0),
                )
                # Inside the lock: a profile re-created under the same (or, on a
                # case-insensitive file system, a case-variant) name must not have
                # its fresh data dir removed by this delete.
                if staged_entry is not None:
                    try:
                        pinned.remove_staged_delete(staged_entry, rmtree_fn=shutil.rmtree)
                    except StorageVolumeUnmountedError as exc:
                        raise StorageVolumeUnmountedError(
                            exc.errno,
                            f"Profile '{name}' removed from store, but external storage went "
                            f"offline or changed before staged data at '{staged_entry.path}' "
                            "could be deleted",
                            str(staged_entry.path),
                        ) from exc
                    except OSError as exc:
                        try:
                            pinned.verify()
                        except StorageVolumeUnmountedError as mount_exc:
                            raise StorageVolumeUnmountedError(
                                mount_exc.errno or errno.ENODEV,
                                f"Profile '{name}' removed from store, but external storage went "
                                f"offline or changed before staged data at '{staged_entry.path}' "
                                "could be deleted",
                                str(staged_entry.path),
                            ) from exc
                        raise OSError(
                            exc.errno or errno.EIO,
                            f"Profile '{name}' removed from store, but staged data at "
                            f"'{staged_entry.path}' could not be deleted: {exc.strerror or exc}",
                            str(staged_entry.path),
                        ) from exc
        logger.info("Deleted profile: %s", name)
        return True

    def list_profiles(self) -> list[Profile]:
        with self._lock:
            with contextlib.suppress(ProfileStoreChangedError):
                self._check_store_current()
            return self._ordered_profiles()

    def set_extension_assignments(self, extension_id: str, profile_names: set[str]) -> int:
        """Apply one extension's membership without overwriting other profile edits."""
        with self._lock:
            profiles = self.list_profiles()
            if not profile_names.issubset(profile.name for profile in profiles):
                raise ProfileStoreChangedError(
                    "Selected profiles no longer exist; reopen extension settings and try again"
                )
            changed = []
            for profile in profiles:
                ids = profile.extension_ids
                should_have = profile.name in profile_names
                if should_have == (extension_id in ids):
                    continue
                changed.append((profile, ids))
                profile.extension_ids = (
                    [*ids, extension_id] if should_have else [x for x in ids if x != extension_id]
                )
            if changed:
                try:
                    self.save_profiles(strict=True)
                except Exception:
                    for profile, ids in changed:
                        profile.extension_ids = ids
                    raise
            return len(changed)

    def get_profile(self, name: str) -> Profile | None:
        """The named profile, read from the shared store if another process changed it."""
        with self._lock:
            with contextlib.suppress(ProfileStoreChangedError):
                self._check_store_current()
            return self.profiles.get(name)

    def _ordered_profiles(self) -> list[Profile]:
        profiles = list(self.profiles.values())
        return [
            p
            for _, p in sorted(
                enumerate(profiles, 1), key=lambda pair: pair[1].display_order or pair[0]
            )
        ]

    def _move_profile(self, name: str, position: int) -> None:
        profiles = [p for p in self._ordered_profiles() if p.name != name]
        profiles.insert(min(position - 1, len(profiles)), self.profiles[name])
        for index, profile in enumerate(profiles, 1):
            profile.display_order = index

    def export_profile(
        self,
        name: str,
        export_path: str,
        include_data: bool = True,
    ) -> tuple[bool, str]:
        try:
            with self._lock, store_lease(PROFILES_FILE, timeout=0.25):
                with contextlib.suppress(ProfileStoreChangedError):
                    self._check_store_current()
                if name not in self.profiles:
                    return False, ProfileExportUnavailable(
                        get_string("export_profile_missing", name=name)
                    )
                known_names = tuple(self.profiles.keys())
                root_identity = self._pin_storage_root()
                data_path = self._data_path(name)
                require_no_pending_delete(
                    data_path, known_profiles=known_names, profiles_file=PROFILES_FILE
                )
                profile = deepcopy(self.profiles[name])
        except StoreLeaseTimeout:
            return False, ProfileExportUnavailable(get_string("launch_store_busy"))
        except (StorageVolumeUnmountedError, PendingProfileDeleteError) as exc:
            return False, str(exc)
        return export_to_zip(
            profile,
            data_path,
            export_path,
            include_data,
            expected_root_identity=root_identity,
            known_profiles=known_names,
            profiles_file=PROFILES_FILE,
        )

    def import_profile(
        self,
        zip_path: str,
        overwrite: bool = False,
        *,
        target_guard: Callable[[str], contextlib.AbstractContextManager[Any]] | None = None,
    ) -> tuple[bool, str]:
        # Decide before extracting: an archive must not write into an existing
        # profile's data unless overwriting, and an overwrite that changes the
        # engine starts from an empty directory (the engines' data do not mix).
        meta = read_profile_meta(zip_path)
        if not isinstance(meta, dict):
            return False, "Invalid profile metadata"
        try:
            normalize_tags(meta.get("tags", []))
            if meta.get("backup_codes") is not None:
                normalize_backup_codes(meta.get("backup_codes"))
        except ValueError as exc:
            return False, str(exc)
        if not valid_display_order(meta.get("display_order")):
            return False, "Invalid display order in archive"
        name = meta.get("name")
        if not isinstance(name, str) or not validate_profile_name(name)[0]:
            return False, "Invalid profile name in archive"
        with (
            self._lock,
            store_lease(PROFILES_FILE),
            contextlib.ExitStack() as lease,
        ):
            guarded_targets: set[str] = set()

            def _enter_target_guard(profile_name: str) -> bool:
                if target_guard is None or profile_name in guarded_targets:
                    return True
                try:
                    lease.enter_context(target_guard(profile_name))
                except ProfileBusyError:
                    return False
                guarded_targets.add(profile_name)
                return True

            target = self._find_name_conflict(name) or name
            if not _enter_target_guard(target):
                return False, ProfileImportBusy(target)
            if name != target and not _enter_target_guard(name):
                return False, ProfileImportBusy(name)
            try:
                lease.enter_context(profile_lease(self._data_path(target)))
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK) or (
                    os.name == "nt" and exc.errno == errno.EACCES
                ):
                    return False, ProfileImportBusy(target)
                raise
            self._check_store_current()
            existing_key = self._find_name_conflict(name)
            if existing_key is not None and not _enter_target_guard(existing_key):
                return False, ProfileImportBusy(existing_key)
            if existing_key is not None:
                if (
                    not overwrite
                    or existing_key.casefold() != name.casefold()
                    or self._find_name_conflict(name, exclude=existing_key) is not None
                ):
                    return False, ProfileImportConflict(name)
                if meta.get("core_version") != self.profiles[existing_key].core_version:
                    return (
                        False,
                        "Cannot change an existing core binding through import; use backed-up core management",
                    )
            else:
                raw_core = meta.get("core_version")
                if isinstance(raw_core, str) and raw_core:
                    return (
                        False,
                        f"Cannot import a new profile with pre-bound core '{raw_core}'; "
                        "import an unbound profile and use backed-up Core Manager activation",
                    )
            # Extraction and metadata commit must both succeed before discarding sessions.
            base = ensure_data_dir(DATA_DIR)
            known_names = tuple(self.profiles.keys())
            with PinnedStorageRoot(
                base,
                mount_check=require_data_dir_mounted,
                identity_fn=storage_root_identity,
            ) as pinned:
                require_no_pending_delete(
                    self._data_path(name), known_profiles=known_names, profiles_file=PROFILES_FILE
                )
                if existing_key is not None and existing_key != name:
                    require_no_pending_delete(
                        self._data_path(existing_key),
                        known_profiles=known_names,
                        profiles_file=PROFILES_FILE,
                    )
                with contextlib.ExitStack() as guards, contextlib.ExitStack() as cleanup:
                    temp_name = f".import_{uuid.uuid4().hex[:8]}"
                    temporary = pinned.mkdir_child(temp_name, mode=0o700)
                    cleanup.callback(pinned.remove_child_tree, temp_name, ignore_errors=True)
                    stage = pinned.ensure_subdir((temp_name, "incoming"), mode=0o700)
                    extracted = pinned.ensure_subdir((temp_name, "extracted"), mode=0o700)
                    old_dir = pathlib.Path(self._data_path(existing_key)) if existing_key else None
                    has_old = existing_key is not None and pinned.exists(existing_key)
                    if old_dir is not None and has_old:
                        guards.enter_context(
                            native_profile_guard(old_dir, self.profiles[existing_key].engine)
                        )
                    pinned.verify()
                    if import_from_zip is _ORIG_IMPORT_FROM_ZIP:
                        success, result = import_from_zip(
                            zip_path,
                            str(extracted),
                            pinned=pinned,
                            base_rel_parts=(temp_name, "extracted"),
                        )
                    else:
                        success, result = import_from_zip(zip_path, str(extracted))
                    if not success:
                        return False, result
                    profile = result
                    expected_engine = (
                        meta.get("engine") if meta.get("engine") in ENGINES else "camoufox"
                    )
                    if profile.name != name or profile.engine != expected_engine:
                        return False, "Profile archive changed during import"
                    if (
                        existing_key is not None
                        and profile.core_version != self.profiles[existing_key].core_version
                    ):
                        return False, "Profile core binding changed during import"
                    if existing_key is None and profile.core_version:
                        return False, "Profile core binding changed during import"
                    if profile.engine == "camoufox":
                        from ..browser import cores as cores_mod

                        extracted_profile_dir = temporary / "extracted" / profile.name
                        try:
                            incoming_ver = cores_mod.inspect_camoufox_profile_version(
                                extracted_profile_dir
                            )
                        except ValueError as exc:
                            return False, f"Invalid incoming Camoufox profile data: {exc}"
                        if existing_key is not None:
                            bound_core = self.profiles[existing_key].core_version
                            old_ver: str | None = None
                            if has_old and self.profiles[existing_key].engine == "camoufox":
                                try:
                                    old_ver = cores_mod.inspect_camoufox_profile_version(old_dir)
                                except ValueError as exc:
                                    return (
                                        False,
                                        f"Existing Camoufox profile data is unreadable: {exc}",
                                    )
                            if (
                                bound_core
                                and old_ver is not None
                                and cores_mod.version_numbers(old_ver)
                                < cores_mod.version_numbers(bound_core)
                            ):
                                return (
                                    False,
                                    "Cannot overwrite profile while a Camoufox core migration is pending",
                                )
                            if (
                                bound_core
                                and incoming_ver is not None
                                and incoming_ver != bound_core
                            ):
                                return (
                                    False,
                                    f"Incoming Camoufox data version ({incoming_ver}) does not match "
                                    f"target core binding ({bound_core})",
                                )
                            if (
                                old_ver is not None
                                and incoming_ver is not None
                                and old_ver != incoming_ver
                            ):
                                return (
                                    False,
                                    f"Incoming Camoufox data version ({incoming_ver}) conflicts with "
                                    f"existing profile data ({old_ver})",
                                )
                    if (
                        old_dir is not None
                        and has_old
                        and (meta.get("engine") or "camoufox") == self.profiles[existing_key].engine
                    ):
                        # Firefox record locks are released if this PID reads/closes their inode.
                        lock_files = {
                            ".parentlock",
                            "parent.lock",
                            "lock",
                            "SingletonLock",
                            "SingletonCookie",
                            "SingletonSocket",
                        }
                        pinned.copy_child_tree(
                            existing_key, (temp_name, "incoming", name), ignore_top=lock_files
                        )
                    extracted_dir = temporary / "extracted" / profile.name
                    if extracted_dir.is_dir():
                        pinned.verify()
                        try:
                            _merge_extracted_no_follow(extracted_dir, stage / profile.name)
                        except StorageVolumeUnmountedError:
                            raise
                        except (ValueError, OSError) as exc:
                            return False, str(exc)
                    pinned.ensure_subdir((temp_name, "incoming", profile.name))
                    if pinned.exists_or_symlink(profile.name) and not (
                        existing_key is not None
                        and pinned.exists(existing_key)
                        and pinned.same_entry(profile.name, existing_key)
                    ):
                        return False, "Target profile data directory already exists"
                    previous = dict(self.profiles)
                    previous_tx = dict(self._import_tx)
                    with self._session_lock:
                        previous_gen = dict(self._persisted_session_gen)
                        previous_stopped = set(self._persisted_session_stopped)
                        previous_instance_id = dict(self._profile_instance_id)
                        previous_max_gen = self._max_persisted_gen
                    backup = temporary / "previous"
                    published = False
                    moved_old = False
                    saved_store = False
                    import_tx = uuid.uuid4().hex
                    import_journal: str | None = None
                    try:
                        pinned.clear_resolved_import_journals(
                            (existing_key or profile.name, profile.name),
                            profiles_file=PROFILES_FILE,
                            strict=True,
                        )
                        import_journal = pinned.record_pending_import(
                            existing_key, profile.name, temp_name, tx_id=import_tx
                        )
                        if os.name == "nt":
                            # Windows refuses to rename a directory while any handle inside it (such as
                            # native_profile_guard's .parentlock handle) is open. store_lease and
                            # profile_lease remain held, and Windows itself still rejects the rename
                            # if an unmanaged Firefox process acquires .parentlock concurrently.
                            guards.close()
                        if existing_key is not None and pinned.exists(existing_key):
                            pinned.rename_child_into_subdir(existing_key, temp_name, "previous")
                            moved_old = True
                        pinned.rename_from_subdir(
                            (temp_name, "incoming"), profile.name, profile.name
                        )
                        published = True
                        if existing_key is not None:
                            del self.profiles[existing_key]
                            self._import_tx.pop(existing_key, None)
                        self.profiles[profile.name] = profile
                        self._import_tx[profile.name] = import_tx
                        with self._session_lock:
                            existing_gen = (
                                self._persisted_session_gen.pop(existing_key, 0)
                                if existing_key is not None
                                else 0
                            )
                            if existing_key is not None:
                                self._persisted_session_stopped.discard(existing_key)
                            floor = max(
                                existing_gen,
                                self._max_persisted_gen,
                                self._latest_session.get(existing_key, 0)
                                if existing_key is not None
                                else 0,
                                self._latest_session.get(profile.name, 0),
                            )
                        fenced_gen = (
                            next_store_generation(PROFILES_FILE, minimum=floor)
                            if existing_gen > 0
                            else 0
                        )
                        with self._session_lock:
                            if existing_key is not None:
                                self._profile_instance_id.pop(existing_key, None)
                            self._profile_instance_id[profile.name] = uuid.uuid4().hex
                            if fenced_gen > 0:
                                self._persisted_session_gen[profile.name] = fenced_gen
                                self._persisted_session_stopped.add(profile.name)
                                self._max_persisted_gen = max(self._max_persisted_gen, fenced_gen)
                            else:
                                self._persisted_session_gen.pop(profile.name, None)
                                self._persisted_session_stopped.discard(profile.name)
                        pinned.verify()
                        self.save_profiles(strict=True)
                        saved_store = True
                        pinned.clear_pending_import(import_journal, strict=True)
                    except Exception as exc:
                        # Disarm staging cleanup before any fallible rollback step so a
                        # failed metadata revert never deletes the original backup in previous/.
                        rollback_cleanup = cleanup.pop_all()
                        if not isinstance(exc, ProfileStoreChangedError):
                            self.profiles.clear()
                            self.profiles.update(previous)
                            self._import_tx.clear()
                            self._import_tx.update(previous_tx)
                            with self._session_lock:
                                self._persisted_session_gen.clear()
                                self._persisted_session_gen.update(previous_gen)
                                self._persisted_session_stopped.clear()
                                self._persisted_session_stopped.update(previous_stopped)
                                self._profile_instance_id.clear()
                                self._profile_instance_id.update(previous_instance_id)
                                self._max_persisted_gen = previous_max_gen
                            if saved_store:
                                try:
                                    self.save_profiles(strict=True)
                                except Exception:
                                    # Rollback save failed: reload from disk so in-memory
                                    # rows match the committed store while previous/ survives.
                                    self.profiles.clear()
                                    self._import_tx.clear()
                                    self._store_digest = None
                                    self._load_profiles()
                                    raise
                        retained = f"; old session retained at {backup}" if moved_old else ""
                        try:
                            pinned.verify()
                            if published:
                                pinned.remove_child_tree(profile.name, rmtree_fn=shutil.rmtree)
                            if moved_old and existing_key is not None:
                                pinned.rename_from_subdir((temp_name,), "previous", existing_key)
                            pinned.clear_pending_import(import_journal)
                        except StorageVolumeUnmountedError as rollback:
                            raise StorageVolumeUnmountedError(
                                rollback.errno or errno.ENODEV,
                                f"Import recovery failed; storage changed{retained}",
                                str(backup if moved_old else temporary),
                            ) from rollback
                        except OSError as rollback:
                            raise OSError(f"Import recovery failed{retained}") from rollback
                        rollback_cleanup.close()
                        raise
                    if existing_key is not None:
                        self._clear_released_session_state(
                            profile.name,
                            previous_persisted_gen=previous_gen.get(existing_key, 0),
                        )
                        if existing_key != profile.name:
                            self._clear_released_session_state(
                                existing_key,
                                previous_persisted_gen=previous_gen.get(existing_key, 0),
                            )
                    logger.info("Registered imported profile: %s", profile.name)
                    return True, profile.name
