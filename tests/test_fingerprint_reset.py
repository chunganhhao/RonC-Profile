from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes import profiles
from src.models.profile import Profile
from src.services.browser.launcher import BrowserLauncher


@pytest.fixture
def setup_reset(monkeypatch):
    bl = BrowserLauncher()
    by_name = {"p": Profile(name="p")}
    pm = SimpleNamespace(profiles=by_name, get_profile=by_name.get)
    reset = Mock(return_value=True)
    monkeypatch.setattr(profiles.fingerprint, "reset", reset)
    yield pm, bl, reset
    bl._active_sessions.clear()


@contextmanager
def busy_profile(bl, state):
    if state == "locked":
        with bl.exclusive("p"):
            yield
    else:
        bl._active_sessions["p"] = SimpleNamespace(poll=lambda: None)
        try:
            yield
        finally:
            bl._active_sessions.clear()


def api_client(pm, bl):
    app = FastAPI()
    app.include_router(profiles.router)
    app.dependency_overrides[profiles.get_profile_manager] = lambda: pm
    app.dependency_overrides[profiles.get_browser_launcher] = lambda: bl
    return TestClient(app)


@pytest.mark.parametrize("state", ["locked", "running"])
def test_api_reset_busy_after_stopped_check(monkeypatch, setup_reset, state):
    pm, bl, reset = setup_reset
    # The initial stopped check cannot guarantee the profile stays stopped.
    monkeypatch.setattr(bl, "is_running", lambda name: False)
    with busy_profile(bl, state):
        response = api_client(pm, bl).delete("/profiles/p/fingerprint")
    reset.assert_not_called()
    assert response.status_code == 409
    assert response.json() == {"detail": profiles._BUSY_DETAIL}


@pytest.mark.parametrize("exists", [True, False])
def test_api_reset_free_profile(setup_reset, exists):
    pm, bl, reset = setup_reset
    reset.return_value = exists
    response = api_client(pm, bl).delete("/profiles/p/fingerprint")
    assert response.status_code == 200
    reset.assert_called_once()
    with bl.exclusive("p"):
        pass
