#!/usr/bin/env python3
"""Verify release tag parity and build bilingual GitHub Release notes from changelogs."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_TAG_RE = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_APP_VER_RE = re.compile(r'^APP_VERSION\s*=\s*"([^"]+)"', flags=re.MULTILINE)
_PROJECT_HEADER_RE = re.compile(r"^\[project\]\s*$")
_SECTION_HEADER_RE = re.compile(r"^\[")
_VER_LINE_RE = re.compile(r'^version\s*=\s*"([^"]+)"\s*$')
_HEADING_RE = re.compile(r"^##\s+")
_GHCR_IMAGE = "ghcr.io/chunganhhao/ronc-profile"


def read_pyproject_version(pyproject_path: Path) -> str:
    """Read `[project].version` using stdlib tomllib (3.11+) or section-scoped fallback (3.10)."""
    raw = pyproject_path.read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        import tomllib

        project = tomllib.loads(raw).get("project")
        ver = project.get("version") if isinstance(project, dict) else None
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
        raise ValueError("Could not locate [project].version in pyproject.toml")

    in_project = False
    for line in raw.splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped:
            continue
        if _PROJECT_HEADER_RE.match(stripped):
            in_project = True
            continue
        if _SECTION_HEADER_RE.match(stripped):
            in_project = False
            continue
        if in_project:
            match = _VER_LINE_RE.match(stripped)
            if match:
                return match.group(1).strip()
    raise ValueError("Could not locate [project].version in pyproject.toml")


def validate_tag(tag: str) -> str:
    match = _TAG_RE.fullmatch(tag.strip())
    if not match:
        raise ValueError(f"Release tag must be strict stable semver vX.Y.Z, got {tag!r}")
    return f"{match.group(1)}.{match.group(2)}.{match.group(3)}"


def verify_repo_version(repo_root: Path, version: str) -> None:
    pyproject_path = repo_root / "pyproject.toml"
    version_py_path = repo_root / "src" / "core" / "version.py"
    if not pyproject_path.is_file():
        raise ValueError(f"Missing {pyproject_path}")
    if not version_py_path.is_file():
        raise ValueError(f"Missing {version_py_path}")

    pyproject_ver = read_pyproject_version(pyproject_path)
    app_match = _APP_VER_RE.search(version_py_path.read_text(encoding="utf-8"))
    if not app_match:
        raise ValueError("Could not locate APP_VERSION in src/core/version.py")

    app_ver = app_match.group(1).strip()
    if pyproject_ver != version:
        raise ValueError(f"pyproject.toml version ({pyproject_ver}) does not match tag ({version})")
    if app_ver != version:
        raise ValueError(
            f"src/core/version.py APP_VERSION ({app_ver}) does not match tag ({version})"
        )


def extract_changelog_section(changelog_path: Path, version: str) -> str:
    if not changelog_path.is_file():
        raise ValueError(f"Missing changelog file: {changelog_path}")
    lines = changelog_path.read_text(encoding="utf-8").splitlines()
    header_re = re.compile(
        rf"^##\s+(?:\[{re.escape(version)}\]|{re.escape(version)})(?:\s+-\s+\d{{4}}-\d{{2}}-\d{{2}})?\s*$"
    )
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if header_re.match(line):
            start_idx = idx + 1
            break
    if start_idx is None:
        raise ValueError(f"Section for version {version} not found in {changelog_path.name}")

    body_lines: list[str] = []
    for line in lines[start_idx:]:
        if _HEADING_RE.match(line):
            break
        body_lines.append(line)
    body = "\n".join(body_lines).strip()
    if not body:
        raise ValueError(f"Section for version {version} is empty in {changelog_path.name}")
    return body


def build_release_notes(repo_root: Path, tag: str, *, verify_version: bool = False) -> str:
    version = validate_tag(tag)
    if verify_version:
        verify_repo_version(repo_root, version)
    en_notes = extract_changelog_section(repo_root / "CHANGELOG.md", version)
    vi_notes = extract_changelog_section(repo_root / "CHANGELOG.vi.md", version)
    return "\n".join(
        [
            f"## English — RonC Profile {tag}",
            "",
            en_notes,
            "",
            "---",
            "",
            f"## Tiếng Việt — RonC Profile {tag}",
            "",
            vi_notes,
            "",
            "---",
            "",
            "### Docker Image (Linux amd64)",
            "",
            "Published separately by the `Docker image` workflow once it succeeds for this stable tag:",
            "",
            "```bash",
            f"docker pull {_GHCR_IMAGE}:{version}",
            "```",
            "",
            "### Upgrade / Cập nhật",
            "",
            "- **Git:** `git pull && pip install -r requirements.txt`",
            "- **Docker Compose (source build / default `docker-compose.example.yml`):** `git pull && docker compose build && docker compose up -d --pull never --wait`",
            f"- **Docker Compose (prebuilt GHCR image):** set `image: {_GHCR_IMAGE}:{version}` in `docker-compose.yml` (remove `build:`), then `docker compose pull && docker compose up -d --pull never --wait`",
            "",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build bilingual GitHub Release notes")
    parser.add_argument("--tag", required=True, help="Stable release tag (vX.Y.Z)")
    parser.add_argument("--repo-root", default=".", help="Path to repository root")
    parser.add_argument(
        "--verify-version",
        action="store_true",
        help="Fail if pyproject.toml or src/core/version.py differs from tag",
    )
    parser.add_argument("--out", help="Write markdown output to this file instead of stdout")
    args = parser.parse_args(argv)

    try:
        markdown = build_release_notes(
            Path(args.repo_root).resolve(),
            args.tag,
            verify_version=args.verify_version,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown, encoding="utf-8")
    else:
        sys.stdout.write(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
