import pytest


@pytest.fixture(autouse=True)
def isolate_browser_bundle(monkeypatch):
    # Unit tests must never edit the installed browser bundle.
    from src.services.browser import runner

    monkeypatch.setattr(runner, "ensure_google_search", lambda executable="": False)


@pytest.fixture(autouse=True)
def isolate_preferences_file(monkeypatch, tmp_path):
    # Appearance changes made by tests must not land in the working directory.
    from src.core import config

    monkeypatch.setattr(config, "PREFERENCES_FILE", str(tmp_path / "preferences.json"))


@pytest.fixture(autouse=True)
def isolate_vault_files(monkeypatch, tmp_path):
    # Vault operations made by tests must never touch the working directory.
    from src.core import config

    monkeypatch.setattr(config, "SECRETS_VAULT_FILE", str(tmp_path / "secrets_vault.json"))
    monkeypatch.setattr(config, "TOTP_VAULT_FILE", str(tmp_path / "totp_vault.json"))


@pytest.fixture(autouse=True)
def isolate_tunnel_home(monkeypatch, tmp_path):
    # Tunnel configs, binaries, and runtime files must never touch host state.
    from src.core import config

    monkeypatch.delenv("RONCPROFILE_TUNNEL_HOME", raising=False)
    monkeypatch.delenv("FOXPROFILE_TUNNEL_HOME", raising=False)
    monkeypatch.setattr(config, "TUNNEL_HOME", str(tmp_path / "tunnels_data"))
