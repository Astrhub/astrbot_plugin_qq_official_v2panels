"""Coordinate public QQ services with the local panel workspace."""

from __future__ import annotations

from .catalog import build_plan
from .store import PanelStore, PanelStoreError


class PanelManager:
    """Keep service bindings in memory and persist only public JSON results."""

    def __init__(self, store: PanelStore, native, extension):
        self.store = store
        self.native = native
        self.extension = extension
        self.owner_token: str | None = None

    def set_owner_token(self, token: str | None) -> None:
        self.owner_token = token if isinstance(token, str) and token else None

    async def refresh_catalog(self, platform_id: str, scene: str) -> dict:
        if self.owner_token is None:
            raise PanelStoreError("service_not_bound")
        instances = await self.native.list_instances()
        refs = [
            item
            for item in instances
            if isinstance(item, dict) and item.get("platform_id") == platform_id
        ]
        if len(refs) != 1:
            raise PanelStoreError("instance_unavailable")
        ref = {**refs[0], "owner_token": self.owner_token}
        result = await self.extension.routed_catalogs(ref, scene)
        if not isinstance(result, dict):
            raise PanelStoreError("catalog_response_invalid")
        self.store.save_catalog(platform_id, scene, result)
        return result

    def plan_draft(
        self,
        platform_id: str,
        scene: str,
        selected: list[str],
        *,
        target_type: str = "all",
        targets: list[str] | None = None,
        menu_only: bool = False,
    ) -> dict:
        routed = self.store.get_catalog(platform_id, scene)
        if routed is None:
            raise PanelStoreError("catalog_not_loaded")
        return build_plan(
            routed,
            selected,
            target_type=target_type,
            targets=targets,
            menu_only=menu_only,
        )
