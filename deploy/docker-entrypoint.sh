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
PROFILE_ROOT="${FOXPROFILE_DATA_DIR:-/data/camoufox_data}"
CACHE_ROOT="${XDG_CACHE_HOME:-/data/.cache}"
SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
CLEAN_LOCKS="$SCRIPT_DIR/clean-profile-locks.sh"

log() {
    printf '[entrypoint] %s\n' "$*"
}

if ! mkdir -p "$PROFILE_ROOT"; then
    log "ERROR: cannot create profile data directory $PROFILE_ROOT"
    exit 1
fi
if ! PROFILE_ROOT=$(CDPATH= cd -- "$PROFILE_ROOT" && pwd -P); then
    log "ERROR: cannot access profile data directory $PROFILE_ROOT"
    exit 1
fi
if [ ! -w "$PROFILE_ROOT" ]; then
    log "ERROR: $PROFILE_ROOT is not writable by uid $(id -u); fix volume ownership or the image user"
    exit 1
fi

if ! mkdir -p "$CACHE_ROOT/fpgen"; then
    log "ERROR: cannot create cache directory $CACHE_ROOT/fpgen"
    exit 1
fi
# Ensure the image's fpgen/data -> /data/.cache/fpgen symlink is never dangling
# even on a fresh bind mount or when XDG_CACHE_HOME is overridden.
if [ -d /data ] && [ -w /data ]; then
    mkdir -p /data/.cache/fpgen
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

# Fetch only when the pinned Camoucat binary, pinned fpgen model, or GeoIP
# database is missing or invalid in /data (for example, first boot or an
# interrupted previous download).
# RONC_PROFILE_PYTHON is an internal override for offline tests/smoke checks.
if ! "$PYTHON_BIN" -c '
import sys
from camoucat.pkgman import installed_verstr
from camoucore.fpgen_model import is_pinned
from camoucore.geolocation import ALLOW_GEOIP, get_mmdb_path, load_geoip_config

installed_verstr()
if not is_pinned():
    sys.exit(1)
if ALLOW_GEOIP:
    cfg = load_geoip_config()
    if not all(get_mmdb_path(v, cfg).is_file() for v in ("ipv4", "ipv6")):
        sys.exit(1)
' >/dev/null 2>&1; then
    echo "Camoucat browser, fpgen model, or GeoIP data missing in /data; fetching pinned assets..." >&2
    "$PYTHON_BIN" -m camoucat fetch
fi

# exec keeps the app as Tini's direct child and keeps the ownership lock open.
exec "$@"
