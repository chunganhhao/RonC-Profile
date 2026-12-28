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
