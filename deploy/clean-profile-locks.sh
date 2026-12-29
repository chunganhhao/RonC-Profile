#!/bin/sh
# Clear browser runtime locks left in profile directories by a dead container.
#
# Run only at container startup, after taking exclusive ownership of the
# profile volume and before starting the app. Never run this while a browser
# can be using a profile below the supplied root.
set -eu

if [ "$#" -ne 1 ]; then
    echo "usage: $0 <profile-root>" >&2
    exit 2
fi

# Use the image's system Python: one process, exact casefold and no symlink
# traversal when opening profile directories. Keep the shell CLI for operators.
exec python3 -I - "$1" <<'PYTHON'
import os
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1])
if (not root.is_dir() or not os.access(root, os.W_OK)
        or str(root.resolve()) != sys.argv[1] or root == Path("/")):
    print(f"profile-locks: profile root is missing or not writable or unsafe: {root}", file=sys.stderr)
    sys.exit(2)

# src/core/config.py:is_reserved_profile_name
reserved = (".ronc-staged-deletes", ".deleting_", ".renaming_", ".importing_", ".import_")
removed = 0
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
with os.scandir(root) as profiles:
    for profile in profiles:
        if profile.name.casefold().startswith(reserved) or not profile.is_dir(follow_symlinks=False):
            continue
        fd = os.open(profile.path, flags)
        try:
            # Keep Firefox's persistent .parentlock and all regular files.
            for name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lock"):
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                path = os.path.join(profile.path, name)
                if not stat.S_ISLNK(info.st_mode):
                    print(f"[profile-locks] WARN: leaving non-symlink {path}", file=sys.stderr)
                    continue
                target = os.readlink(name, dir_fd=fd)
                os.unlink(name, dir_fd=fd)
                print(f"[profile-locks] removed {path} -> {target}")
                removed += 1
        finally:
            os.close(fd)
print(f"[profile-locks] done ({removed} removed)")
PYTHON
