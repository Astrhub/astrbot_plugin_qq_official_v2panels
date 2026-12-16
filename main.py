"""Manage QQ V2 command-panel drafts and publish a reserved panel after explicit admin confirmation."""

from __future__ import annotations

import secrets
from typing import Protocol

from astrbot.api import AstrBotConfig
from astrbot.api.star import (
    Context,
    ServiceRequirement,
    Star,
    StarTools,
    requires_services,
    service_contract,
)

from .control import NAME, Control
from .manager import PanelManager
from .store import PanelStore


PROVIDER = "astrhub/astrbot_plugin_qq_official_v2adapter"
OWNER_SERVICE = "panel-owner"


@service_contract(OWNER_SERVICE)
class PanelOwner(Protocol):
    """Accept one provider binding challenge for this plugin load."""

    async def accept_binding(self, challenge: str, token: str) -> bool:
        """Accept only the current one-time challenge."""
        ...


@requires_services(
    [
        ServiceRequirement("extension", PROVIDER, "qq-extension"),
        ServiceRequirement("events", PROVIDER, "qq-events"),
        ServiceRequirement("native", PROVIDER, "qq-native"),
    ]
)
class QQV2Panels(Star):
    """Own local command-panel drafts and migration snapshots."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config
        self._challenge: str | None = None
        self._token: str | None = None
        self.store: PanelStore | None = None
        self.workspace: PanelManager | None = None

    @property
    def enabled(self) -> bool:
        return self.config is None or self.config.get("enabled", True) is True

    async def initialize(self) -> None:
        self.control = Control(self)
        try:
            if self.enabled:
                self.store = PanelStore(StarTools.get_data_dir(NAME) / "panels.sqlite3")
                self.context.service.provide((PanelOwner, self))
                self.context.service.attach(self)
            self.control.register()
        except Exception:
            await self.terminate()
            raise

    async def on_services_ready(self) -> None:
        await self.on_services_lost()
        meta = self.context.get_registered_star(NAME)
        if self.store is None or meta is None or meta.star_cls is not self:
            return
        self._challenge = secrets.token_urlsafe(32)
        try:
            bound = await self.events.bind(meta.plugin_id, OWNER_SERVICE, self._challenge)
            if bound and self._token and self.store is not None:
                self.workspace = PanelManager(
                    self.store, self.context, self.native, self.extension, self._token
                )
        finally:
            self._challenge = self._token = None

    async def accept_binding(self, challenge: str, token: str) -> bool:
        """Consume the current challenge and keep the owner token in memory only."""
        if (
            type(challenge) is not str
            or challenge != self._challenge
            or type(token) is not str
            or not token
        ):
            return False
        self._challenge = None
        self._token = token
        return True

    async def on_services_lost(self) -> None:
        self._challenge = self._token = None
        if self.workspace is not None:
            self.workspace.revoke()
            self.workspace = None

    async def terminate(self) -> None:
        await self.on_services_lost()
        self.control.close()
        if self.store is not None:
            self.store.close()
            self.store = None
