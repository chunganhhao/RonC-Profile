from pathlib import Path

import pytest

from src.core.env import env_get


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "browser: launches the real fingerprint-chromium build (skipped when not installed)",
    )


@pytest.fixture(scope="session")
def chrome_exe() -> Path:
    """The installed browser, or skip. RONCPROFILE_CHROME_EXECUTABLE overrides it."""
    override = env_get("CHROME_EXECUTABLE")
    if override:
        return Path(override)
    from chrome_engine.fetch import installed_executable

    exe = installed_executable()
    if exe is None:
        pytest.skip("fingerprint-chromium not installed (python -m chrome_engine fetch)")
    return exe
