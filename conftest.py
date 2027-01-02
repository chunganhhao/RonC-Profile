import os

# Unconditionally isolate pytest and its child subprocesses from repo-local .env
# and inherited production storage/store env vars before any package __init__
# (such as chrome_engine/__init__.py) imports src.core.config.
os.environ["RONCPROFILE_IGNORE_DOTENV"] = "1"
os.environ["FOXPROFILE_IGNORE_DOTENV"] = "1"
for _var in (
    "DATA_DIR",
    "PROFILES_FILE",
    "PROXY_POOL_FILE",
    "WARMING_FILE",
    "EXTENSIONS_FILE",
    "EXTENSIONS_DIR",
    "PREFERENCES_FILE",
    "TOTP_VAULT_FILE",
    "SECRETS_VAULT_FILE",
    "LEASE_DIR",
    "LOG_DIR",
    "CORE_HOME",
    "CORE_BACKUP_HOME",
    "TUNNEL_HOME",
):
    os.environ.pop(f"RONCPROFILE_{_var}", None)
    os.environ.pop(f"FOXPROFILE_{_var}", None)
