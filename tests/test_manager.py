import asyncio

import pytest

from astrbot_plugin_qq_official_v2panels.manager import PanelManager
from astrbot_plugin_qq_official_v2panels.store import PanelStore, PanelStoreError


class Native:
    async def list_instances(self):
        return [{"platform_id": "qq-test", "generation": 2}]


class Extension:
    async def routed_catalogs(self, ref, scene):
        assert ref == {
            "platform_id": "qq-test",
            "generation": 2,
            "owner_token": "secret",
        }
        return {
            "scene": scene,
            "primary": {"scene": scene, "version": "v1", "nodes": []},
            "variants": [{"scene": scene, "version": "v1", "nodes": []}],
        }


class DuplicateNative:
    async def list_instances(self):
        return [
            {"platform_id": "qq-test", "generation": 2},
            {"platform_id": "qq-test", "generation": 3},
        ]


def test_refresh_catalog_keeps_owner_token_out_of_persisted_json(tmp_path):
    store = PanelStore(tmp_path / "panels.sqlite3")
    manager = PanelManager(store, Native(), Extension())
    manager.set_owner_token("secret")

    try:
        result = asyncio.run(manager.refresh_catalog("qq-test", "group"))
        assert result["scene"] == "group"
        assert "owner_token" not in str(store.get_catalog("qq-test", "group"))
    finally:
        store.close()


def test_refresh_catalog_rejects_ambiguous_instance_identity(tmp_path):
    store = PanelStore(tmp_path / "panels.sqlite3")
    manager = PanelManager(store, DuplicateNative(), Extension())
    manager.set_owner_token("secret")

    try:
        with pytest.raises(PanelStoreError, match="instance_unavailable"):
            asyncio.run(manager.refresh_catalog("qq-test", "group"))
    finally:
        store.close()
