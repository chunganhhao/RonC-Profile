"""Owned temporary server for Web UI rendered checks; never production data."""

import argparse
import json
import os
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ronc-ui-fixture-") as temp:
        root = Path(temp)
        for key in list(os.environ):
            if key.startswith(("RONCPROFILE_", "FOXPROFILE_")):
                os.environ.pop(key, None)
        os.environ["RONCPROFILE_IGNORE_DOTENV"] = "1"
        for key, name in {
            "PROFILES_FILE": "profiles.json",
            "PROXY_POOL_FILE": "proxies.json",
            "WARMING_FILE": "warming.json",
            "DATA_DIR": "data",
            "LOG_DIR": "logs",
            "TUNNEL_HOME": "tunnels",
            "LEASE_DIR": "leases",
            "CORE_HOME": "cores",
            "CORE_BACKUP_HOME": "backups",
            "CHROME_HOME": "chrome",
            "EXTENSIONS_FILE": "extensions.json",
            "EXTENSIONS_DIR": "extensions",
            "PREFERENCES_FILE": "preferences.json",
            "TOTP_VAULT_FILE": "totp_vault.json",
            "SECRETS_VAULT_FILE": "secrets_vault.json",
        }.items():
            os.environ["RONCPROFILE_" + key] = str(root / name)
        os.environ["RONCPROFILE_API_TOKEN"] = "fixture-token-" + "t" * 32
        os.environ["RONCPROFILE_LANG"] = "en"
        data = {}
        for name, uid, group in [
            ("Studio Gmail", "studio@example.test", "Gmail"),
            ("Research", "research@example.test", "AGY"),
        ]:
            data[name] = {
                "name": name,
                "os_type": "macos",
                "account_uid": uid,
                "group": group,
                "tags": [group, "Gemini Pixel"],
                "notes": "Review before signing in",
            }
        (root / "profiles.json").write_text(json.dumps(data))
        import uvicorn

        from src.api.app import create_app
        from src.core.container import Container
        from src.services.browser import chrome_prefetch

        chrome_prefetch.start = lambda log=None: False
        uvicorn.run(create_app(Container()), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
