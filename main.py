"""Manage QQ V2 command-panel drafts without publishing remote resources."""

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

from .manager import PanelManager
from .store import PanelStore


PROVIDER = "astrhub/astrbot_plugin_qq_official_v2adapter"
NAME = "astrbot_plugin_qq_official_v2panels"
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

    async def initialize(self):
        """Create this plugin's data directory and attach public QQ services."""
        self.context.service.provide((PanelOwner, self))
        self.context.service.attach(self)
        data_dir = StarTools.get_data_dir(NAME)
        self.store = PanelStore(data_dir / "panels.sqlite3")

    async def on_services_ready(self):
        """Bind this plugin load to the provider without persisting the token."""
        if self.store is None:
            return
        self._token = None
        self.workspace = PanelManager(self.store, self.native, self.extension)
        meta = self.context.get_registered_star(NAME)
        if meta is None or meta.star_cls is not self:
            return
        self._challenge = secrets.token_urlsafe(32)
        try:
            if not await self.events.bind(
                meta.plugin_id, OWNER_SERVICE, self._challenge
            ):
                self._token = None
                return
        finally:
            self._challenge = None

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
        if self.workspace is not None:
            self.workspace.set_owner_token(token)
        return True

    async def on_services_lost(self):
        """Drop service bindings when the provider unloads or changes generation."""
        self._challenge = None
        self._token = None
        if self.workspace is not None:
            self.workspace.set_owner_token(None)

    async def terminate(self):
        """Close only this plugin's local store."""
        if self.store is not None:
            self.store.close()
            self.store = None
        self.workspace = None
