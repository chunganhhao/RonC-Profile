# Coding Standards (Review Reference)

Review-time judgement calls for RonC Profile. Automated lint and formatting live in `pyproject.toml` and `.github/workflows/ci.yml`; use `GLOSSARY.md` terms (**Profile**, **Browser Core**, **Stability Bar**).

## Concurrency, Leases & Cross-OS File Integrity

- Read `docs/adr/0001-profile-lease-and-toctou-boundary.md` before changing `lease.py`, `fingerprint.py`, `cores.py`, `runner.py`, or `cookie_tool.py`.
- Separate I/O failures from malformed input: propagate `OSError` before overwriting or regenerating; allow regeneration only on `ValueError` from bytes that were actually read.
- Reuse the shared stat-signature helpers: `_fp_stat_sig` whenever comparing `os.fstat` against `os.lstat`, and `_file_sig` / `_dir_sig` for `os.lstat`-only tree snapshots. Avoid ad-hoc stat tuples.
- Keep long-running traversal and hashing outside `store_lease`.
- For absent-target publication (`expect_absent=True`), publish atomically with `os.link` and fail closed when unsupported; treat uncoordinated writes after the final check on existing files as the shared-lease boundary documented in ADR-0001.

## Fault-Injection & Regression Test Hygiene

- Arm fault-injection hooks at the exact target guard phase (triggered from the preceding step rather than a fragile global call counter) and scope stream or I/O spies to the exact file, mode, and expected payload.
- Assert the exact injection count (`== 1`), the exact diagnostic reason (not a broad exception or `AttributeError`), and forbidden side effects (`browser_calls == 0`, no stray temp files).
- Keep test modules cohesive: place new subsystem race or migration tests in dedicated files instead of growing monolithic test suites.

## Environment Precedence & Test Isolation

- Keep `Dockerfile` image defaults under lower-precedence `FOXPROFILE_*` `ENV` keys so both `docker run -e RONCPROFILE_*` and legacy `-e FOXPROFILE_*` override cleanly while `docker exec` retains `/data/*` defaults.
- In `docker-compose.example.yml`, use unset-only outer fallback (`${RONCPROFILE_X-${FOXPROFILE_X...}}`) for tokens and boolean/mode flags so explicit empty primary values (`""`) fail closed instead of resurrecting legacy values; keep `:-` only for published `PORT` so blank never binds an ephemeral port.
- Whenever a test or script strips `RONCPROFILE_*` / `FOXPROFILE_*` from a child `env`, restore `RONCPROFILE_IGNORE_DOTENV="1"` (and `FOXPROFILE_IGNORE_DOTENV="1"` when setting legacy keys) so repo-local `.env` files cannot override fixture paths.
- Tests that construct `Container()` or run Uvicorn in-process after `src.services.profile.manager` / `src.core.container` are imported must `monkeypatch.chdir(tmp_path)`, patch the copied module bindings (`manager.PROFILES_FILE`, `manager.DATA_DIR`, `container.LOG_DIR`), and assert the effective paths resolve inside `tmp_path`.

## Release, Bilingual & Open-Source Hygiene

- Keep version parity across `pyproject.toml`, `src/core/version.py` (`APP_VERSION`), `CHANGELOG.md`, and `CHANGELOG.vi.md` (verified by `python3 scripts/release_notes.py --tag vX.Y.Z --verify-version`).
- Keep user-facing copy bilingual (`src/core/strings.py` `en` + `vi`, `README.md` + `README.vi.md`) and follow `GLOSSARY.md` terminology.
- Use only documentation-range IPs (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`), placeholder credentials, and repo-relative paths in tracked files, fixtures, docs, and commits.
