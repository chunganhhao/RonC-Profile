# ADR-0001: Profile Lease and TOCTOU Boundary

- **Status:** Accepted (`2027-01-02`, Spec `#137` / Issue `#138` / PR `#142`)

## Context

Concurrent in-place Profile restores, transient Linux Camoufox `lock` symlinks, and cross-OS filesystem stat quirks exposed repeated TOCTOU windows across launch, migration, and cookie operations. Without a documented threat-model boundary, reviews repeatedly reopened post-check rename races that no single-writer syscall can close.

## Decision

1. **Lease and Concurrent-Write Boundary**
   `profile_lease` (`src/services/browser/lease.py`) coordinates RonC operations on a Profile directory and blocks swaps or mutations occurring *during* verification or pre-publish reads. POSIX and Windows offer no atomic compare-and-swap rename for existing files, so protecting against arbitrary uncoordinated writes *after* the final check or between the final stat and `os.rename`/`os.replace` requires cooperating writers holding the shared `profile_lease`.

2. **Fingerprint Persistence (`src/services/browser/fingerprint.py`)**
   - Always open and stat no-follow; prefer `dir_fd` operations where supported (`_SUPPORTS_LEASED_DIR_FD_WRITE`).
   - Verify `(stat_sig, raw_bytes)` before temp-file creation and again immediately before publish, including a post-read no-follow re-stat.
   - For absent targets (`expect_absent=True`, such as deferred migration saves), publish atomically via `os.link` and fail closed on `FileExistsError`, `OSError`, or `NotImplementedError` rather than falling back to `os.rename`/`os.replace`.
   - Propagate initial read `OSError` before generation; regenerate only on `ValueError` from bytes that were actually read.

3. **Migration Tree Digest (`src/services/browser/cores.py`)**
   - `_snapshot_profile_tree_metadata` runs a strict no-follow `os.walk(..., onerror=...)` rejecting symlinks, non-regular files, and traversal errors, while skipping root-level Widevine CDM directories (`is_widevine_cdm_dir_name`) and root-level persistent lockfiles (`_PERSISTENT_LOCKFILES`).
   - It records directory signatures (`_dir_sig`) and regular-file signatures (`_file_sig`, including `st_ctime_ns`), and re-verifies every remaining walked directory and regular file after traversal.
   - `_compute_profile_tree_digest` compares before/after snapshots around hashing, feeds sorted `(normalized_relative_path, file_sha256)` pairs into `_tree_digest_from_hashes` (so both file contents and relative paths/renames affect `data_sha256`, while filesystem metadata such as mtime/inode is excluded), and runs strictly outside `store_lease`.

4. **CPython 3.12 Windows `os.fstat` vs `os.lstat` `st_ctime_ns` Divergence**
   On Windows CPython 3.12, `os.fstat(fd).st_ctime_ns` returns NTFS `ChangeTime` while `os.lstat(path).st_ctime_ns` returns `CreationTime`. `_fp_stat_sig` omits `st_ctime_ns` on Windows (`_IS_WINDOWS = os.name == "nt"`), relying on `(st_dev, st_ino, st_size, st_mtime_ns)` plus full `cur_bytes != expected_bytes` verification, while POSIX keeps the full 5-tuple. `_dir_sig` and `_file_sig` in `cores.py` compare `os.lstat` against `os.lstat` only, so they retain `st_ctime_ns` on all platforms.

## Consequences

- Reviews verify changes against mutations inside the verification window and treat uncoordinated post-check replacement of existing files as an explicit shared-lease boundary instead of reopening iterative TOCTOU rounds.
- Every future change to `lease.py`, `fingerprint.py`, `cores.py`, `runner.py`, or `cookie_tool.py` preserves these invariants and checks cross-OS stat compatibility via the shared helpers.
