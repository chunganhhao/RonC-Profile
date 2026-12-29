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

PROFILE_ROOT=$1
if [ ! -d "$PROFILE_ROOT" ] || [ ! -w "$PROFILE_ROOT" ]; then
    echo "profile-locks: profile root is missing or not writable: $PROFILE_ROOT" >&2
    exit 2
fi
removed=0

for dir in "$PROFILE_ROOT"/* "$PROFILE_ROOT"/.[!.]* "$PROFILE_ROOT"/..?*; do
    [ -d "$dir" ] || continue
    # Never follow a symlinked profile directory.
    if [ -L "$dir" ]; then
        continue
    fi
    # Preserve interrupted delete/rename/import transactions for the app to
    # resolve. These names are reserved by src/core/config.py.
    case "${dir##*/}" in
        .ronc-staged-deletes* | .deleting_* | .renaming_* | .importing_* | .import_*)
            continue
            ;;
    esac

    # Chromium's ProcessSingleton creates these root-level symlinks. Firefox
    # creates the `lock` symlink. All are dangling/stale here: this container
    # exclusively owns the profile data root and has not started the app yet.
    # Firefox's `.parentlock` is deliberately kept: it is a persistent fcntl
    # lock file, not a stale PID/hostname marker. Only unlink links; never
    # follow them or touch profile data.
    for name in SingletonLock SingletonCookie SingletonSocket lock; do
        path="${dir%/}/$name"
        if [ ! -L "$path" ]; then
            if [ -e "$path" ]; then
                printf '[profile-locks] WARN: leaving non-symlink %s\n' "$path" >&2
            fi
            continue
        fi
        target=$(readlink "$path" 2>/dev/null || printf '?')
        rm -f -- "$path"
        printf '[profile-locks] removed %s -> %s\n' "$path" "$target"
        removed=$((removed + 1))
    done
done

printf '[profile-locks] done (%s removed)\n' "$removed"
