import logging
import threading
from collections.abc import Callable

from ..interfaces.protocols import IBrowserLauncher, IProfileManager, IProxyService
from .config import LOG_DIR, LOG_LEVEL
from .events import EventBus
from .logging import setup_logging


class Container:
    def __init__(self) -> None:
        setup_logging(LOG_DIR, getattr(logging, LOG_LEVEL, logging.INFO))
        self._instances: dict = {}
        # The first API requests arrive on several worker threads at once; each
        # service must be built exactly once or they would hold separate state.
        self._lock = threading.RLock()

    def _get(self, key: str, build: Callable[[], object]):
        instance = self._instances.get(key)
        if instance is None:
            with self._lock:
                instance = self._instances.get(key)
                if instance is None:
                    instance = self._instances[key] = build()
        return instance

    @property
    def event_bus(self) -> EventBus:
        return self._get("eb", EventBus)

    @property
    def profile_manager(self) -> IProfileManager:
        from ..services.profile.manager import ProfileManager

        return self._get("pm", lambda: ProfileManager(warming_scheduler=self.warming_scheduler))

    @property
    def browser_launcher(self) -> IBrowserLauncher:
        from ..services.browser.launcher import BrowserLauncher

        return self._get("bl", lambda: BrowserLauncher(tunnel_manager=self.tunnel_manager))

    @property
    def tunnel_manager(self):
        from ..services.tunnels.manager import TunnelManager

        return self._get("tm", TunnelManager)

    @property
    def proxy_service(self) -> IProxyService:
        from ..services.proxy.service import ProxyService

        return self._get("ps", ProxyService)

    @property
    def proxy_pool(self):
        from ..services.proxy.pool import ProxyPoolService

        return self._get("pp", ProxyPoolService)

    @property
    def warming_scheduler(self):
        from ..services.warming.scheduler import WarmingSchedulerService

        return self._get("ws", WarmingSchedulerService)

    @property
    def extension_service(self):
        from ..services.browser.extensions import ExtensionService

        return self._get("es", ExtensionService)

    @property
    def update_checker(self):
        from ..services.updates import UpdateCheckerService

        return self._get("uc", UpdateCheckerService)

    @property
    def totp_vault(self):
        return self.vault_coordinator.totp_vault

    @property
    def secrets_vault(self):
        return self.vault_coordinator.secrets_vault

    @property
    def vault_coordinator(self):
        def _build():
            from ..services.totp.vault import TotpVaultService
            from ..services.vault.coordinator import VaultCoordinator
            from ..services.vault.secrets_vault import SecretsVaultService

            sv = SecretsVaultService()
            tv = TotpVaultService(auto_load=False)
            return VaultCoordinator(secrets_vault=sv, totp_vault=tv)

        return self._get("vc", _build)
