#!/bin/sh
set -eu

# A named volume mounted at /data starts with the browser cache baked into the
# image; a bind mount starts empty. Fetch the pinned default browser only when
# it is not installed yet, so normal restarts do not touch the network here.
if ! /app/.venv/bin/python -c "from camoucat.pkgman import installed_verstr; installed_verstr()" >/dev/null 2>&1; then
    echo "Camoucat browser not found in /data; downloading the pinned build..." >&2
    /app/.venv/bin/python -m camoucat fetch
fi

exec "$@"
