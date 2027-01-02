#!/bin/sh
# Container entrypoint for RonC Profile.
#
# The image does NOT bake the browser cache, GeoIP database, or fpgen model.
# At startup this script takes exclusive ownership of the profile volume,
# clears stale browser runtime lock symlinks left by a previous container,
# ensures persistent /data cache directories exist, and fetches any missing
# runtime assets into /data so normal restarts and container recreates reuse them.
set -eu

PYTHON_BIN="${RONC_PROFILE_PYTHON:-/app/.venv/bin/python}"
if [ "${RONCPROFILE_DATA_DIR+set}" = "set" ]; then
    PROFILE_ROOT="$RONCPROFILE_DATA_DIR"
elif [ "${FOXPROFILE_DATA_DIR+set}" = "set" ]; then
    PROFILE_ROOT="$FOXPROFILE_DATA_DIR"
else
    PROFILE_ROOT="$HOME/camoufox_data"
fi
export RONCPROFILE_DATA_DIR="$PROFILE_ROOT"
unset FOXPROFILE_DATA_DIR
SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
CLEAN_LOCKS="$SCRIPT_DIR/clean-profile-locks.sh"

log() {
    printf '[entrypoint] %s\n' "$*"
}

# The image sets HOME=/data. Profiles must be its dedicated direct child:
# don't create a directory, lock, or remove links via a redirected root.
if [ -z "$HOME" ] || [ "$HOME" = "/" ] || [ ! -d "$HOME" ] ||
   [ "$(CDPATH= cd -- "$HOME" && pwd -P)" != "$HOME" ]; then
    log "ERROR: HOME must be the canonical absolute mount path"
    exit 1
fi
if [ "$PROFILE_ROOT" != "$HOME/camoufox_data" ] || [ -L "$PROFILE_ROOT" ]; then
    log "ERROR: unsafe profile root; expected a non-symlink $HOME/camoufox_data"
    exit 1
fi
if ! mkdir -p -- "$PROFILE_ROOT"; then
    log "ERROR: cannot create profile data directory $PROFILE_ROOT"
    exit 1
fi
if [ ! -w "$PROFILE_ROOT" ]; then
    log "ERROR: $PROFILE_ROOT is not writable by uid $(id -u); fix volume ownership or the image user"
    exit 1
fi

OWNER_LOCK="$PROFILE_ROOT/.ronc-profile-owner.lock"

# Hold exclusive ownership of the profile data root for this container's whole
# lifetime (fd 9 is inherited by the app after exec below). A second container
# using the same profile volume must not clean locks or start browsers.
if ! command -v flock >/dev/null 2>&1; then
    log "ERROR: flock is required to protect the profile data root; refusing to start"
    exit 1
fi
if [ -L "$OWNER_LOCK" ] || { [ -e "$OWNER_LOCK" ] && [ ! -f "$OWNER_LOCK" ]; }; then
    log "ERROR: unsafe profile ownership lock path: $OWNER_LOCK"
    exit 1
fi
exec 9>>"$OWNER_LOCK"
if ! flock -n 9; then
    log "ERROR: profile data root $PROFILE_ROOT is held by another running container (or its filesystem does not support flock); refusing to start"
    exit 1
fi

if [ ! -x "$CLEAN_LOCKS" ]; then
    log "ERROR: profile-lock cleanup helper is missing at $CLEAN_LOCKS"
    exit 1
fi

# Only now, as the exclusive owner and before the app starts, remove locks left
# behind by a previous container whose hostname/PID no longer exist.
log "acquired profile data ownership: $PROFILE_ROOT"
"$CLEAN_LOCKS" "$PROFILE_ROOT"

# The image's fpgen/data link points here even with a custom XDG_CACHE_HOME.
mkdir -p "$HOME/.cache/fpgen"
# RONC_PROFILE_PYTHON is an internal override for offline smoke tests.
probe="$SCRIPT_DIR/check-browser-assets.py"
"$PYTHON_BIN" "$probe" || {
    status=$?
    [ "$status" -eq 3 ] || exit "$status"
    log "Fetching missing or invalid browser assets..."
    "$PYTHON_BIN" -m camoucat fetch
    "$PYTHON_BIN" "$probe" || {
        log "ERROR: assets still invalid after fetch; refusing to start"
        exit 1
    }
}

# exec keeps the app as Tini's direct child and keeps the ownership lock open.
unset GITHUB_TOKEN
exec "$@"
