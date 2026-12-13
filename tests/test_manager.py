from copy import deepcopy
from types import SimpleNamespace

import pytest

from astrbot_plugin_qq_official_v2panels.catalog import CatalogError
from astrbot_plugin_qq_official_v2panels.manager import PanelManager
from astrbot_plugin_qq_official_v2panels.store import PanelStoreError, RevisionConflict


@pytest.fixture
def services(instance, store, catalog):
    config = {"platform": [{"id": instance.platform_id, "type": "qq_official_v2",
                            "appid": instance.appid, "enable": True}]}
    refs = [{"platform_id": instance.platform_id, "generation": instance.generation}]

    class Provider:
        async def list_instances(self):
            return refs

        async def routed_catalogs(self, ref, scene):
            assert ref == refs[0] | {"owner_token": "fixture-private"}
            return {"scene": scene, "primary": catalog, "variants": [catalog]}

        async def observed_targets(self, ref, scene, targets):
            return {"observed": targets, "missing": [] if "no" not in targets else ["no"]}

        async def command_catalog(self, ref, scene, options):
            if options["unified_msg_origin"] == "qq-test:GroupMessage:001":
                return catalog
            other = deepcopy(catalog)
            other["version"] = "v2"
            other["nodes"][0]["enabled"] = False
            return other

    provider = Provider()
    manager = PanelManager(store, SimpleNamespace(get_config=lambda: config), provider, provider, "fixture-private")
    return manager, refs, config


async def test_live_binding_confirmation_and_changed_source(services, instance, draft, catalog, store):
    manager, refs, _ = services
    catalog["owner_token"] = "fixture-private"
    view = await manager.load(instance, "group")
    assert "fixture-private" not in str(view)
    assert "fixture-private" not in str(list(store.db.iterdump()))
    assert "owner_token" not in refs[0]
    body = {"draft": draft, "revision": 0}
    plan = await manager.preview(instance, "group", body)
    body["preview_id"] = plan["preview_id"]
    with pytest.raises(RevisionConflict):
        await manager.preview(instance, "group", body, save=True)
    body["confirm"] = True
    catalog["nodes"][0]["binding"] = "c" * 64
    with pytest.raises(RevisionConflict):
        await manager.preview(instance, "group", body, save=True)
    assert store.get_draft(instance, "group")["revision"] == 0
    body["preview_id"] = (await manager.preview(instance, "group", body))["preview_id"]
    await manager.preview(instance, "group", body, save=True)
    assert store.get_draft(instance, "group")["bindings"] == {"help": "c" * 64}


async def test_ambiguous_generation_and_rebind(services, instance):
    manager, refs, config = services
    stamp = manager.stamp(instance)
    refs.append(dict(refs[0], generation="new"))
    with pytest.raises(PanelStoreError):
        await manager.resolve(instance.platform_id, stamp)
    refs.pop()
    config["platform"][0]["appid"] = "new"
    with pytest.raises(RevisionConflict):
        await manager.resolve(instance.platform_id, stamp)
    manager.revoke()
    with pytest.raises(PanelStoreError):
        await manager.instances()


async def test_check_each_target_on_preview_and_save(services, instance, draft):
    manager, _, _ = services
    body = {"draft": draft, "revision": 0}
    draft["intent"].update(target_type="specific", targets=["001"])
    plan = await manager.preview(instance, "group", body)
    assert plan["items"][0]["name"] == "/help"
    draft["intent"]["targets"].append("002")
    with pytest.raises(CatalogError, match="不可用"):
        await manager.preview(instance, "group", body)
    draft["intent"]["targets"] = ["no"]
    with pytest.raises(CatalogError, match="有效聊天"):
        await manager.preview(instance, "group", body, save=True)
