"""Offline Docker startup probe. Only exit 3 requests a fetch."""

import configparser
import os
import sys
from pathlib import Path

import maxminddb
from camoucat.multiversion import get_active_path
from camoucat.pkgman import PKGMAN, CamoucatNotInstalled, launch_path
from camoucore.fpgen_model import is_pinned
from camoucore.geolocation import get_mmdb_path, load_geoip_config


def main() -> int:
    pin = PKGMAN.pins.effective_pin()
    if not pin:
        sys.exit("Camoucat requires the release pin. Restore it with camoucat set --release.")
    # Never call launch_path() without a build: that may fetch or remove legacy data.
    active = get_active_path()
    if active is None:
        return 3
    try:
        binary = Path(launch_path(active))
    except CamoucatNotInstalled:
        binary = None
    if (
        not binary
        or binary.is_symlink()
        or not binary.is_file()
        or not binary.stat().st_size
        or not os.access(binary, os.X_OK)
    ):
        broken = "executable"
    else:
        from src.services.browser.cores import CAMOUFOX_RELEASES, _read_camoufox_app_version

        try:
            version = _read_camoufox_app_version(binary)
        except configparser.Error:  # Invalid interpolation while reading [App] Version.
            version = None
        broken = "" if version == pin.spec and version in CAMOUFOX_RELEASES else "application.ini"
    if broken:
        # A plain fetch skips the same version, even for a partial installation.
        sys.exit(
            f"Broken Camoucat {broken}. Stop the service, move only {active} outside the "
            "browser cache, then restart to fetch it again. Keep the data volume."
        )
    if not is_pinned():
        return 3
    config = load_geoip_config()
    for path in {get_mmdb_path(v, config) for v in ("ipv4", "ipv6")}:
        if not path.is_file():
            return 3
        try:
            with maxminddb.open_database(str(path)) as db:
                db.metadata()
        except (OSError, ValueError, maxminddb.InvalidDatabaseError):
            return 3
    return 0


if __name__ == "__main__":
    # The image runs this script from /usr/local/bin, not the application package.
    sys.path.insert(0, "/app")
    sys.exit(main())
