from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_qq_official_v2panels.catalog import CatalogError
from astrbot_plugin_qq_official_v2panels.manager import PanelManager
from astrbot_plugin_qq_official_v2panels.store import PanelStoreError, PanelWriteDisabled, RevisionConflict


def refused(code):
    error = RuntimeError(code)
    error.code = code
    return error


@pytest.fixture
def services(instance, store, catalog, status):
    config = {"platform": [{"id": instance.platform_id, "type": "qq_official_v2",
                            "appid": instance.appid, "enable": True}]}
    refs = [{"platform_id": instance.platform_id, "generation": instance.generation}]

    class Provider:
        def __init__(self):
            self.status = status
            self.create_panel = AsyncMock()
            self.update_panel = AsyncMock()
            self.delete_panel = AsyncMock()

        async def list_instances(self):
            return refs

        async def routed_catalogs(self, ref, scene):
            assert ref == refs[0] | {"owner_token": "fixture-private"}
            return {"scene": scene, "primary": catalog, "variants": [catalog]}

        async def panel_status(self, ref, scene):
            assert ref == refs[0] | {"owner_token": "fixture-private"}
            if isinstance(self.status, Exception):
                raise self.status
            return self.status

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


async def test_duplicate_catalog_version_with_different_content_is_rejected(services, instance, draft, catalog):
    manager, _, _ = services

    async def duplicate(ref, scene, options):
        result = deepcopy(catalog)
        if options["unified_msg_origin"].endswith(":002"):
            result["nodes"][0]["description"] = "changed"
        return result

    manager.extension.command_catalog = duplicate
    draft["intent"].update(target_type="specific", targets=["001", "002"])
    with pytest.raises(CatalogError, match="版本相同"):
        await manager.preview(instance, "group", {"draft": draft, "revision": 0})


async def test_reserve_requires_a_saved_live_preview_even_without_commands(services, instance, catalog, store, snapshot):
    manager, _, _ = services
    snapshot["settings"]["draft_panels"]["group"]["selected"] = []
    store.import_snapshot(instance, snapshot)
    request = {"confirm": True, "version": 0, "revision": 1}
    with pytest.raises(RevisionConflict):
        await manager.coordinate(instance, "group", "reserve", request)
    body = {"draft": store.get_draft(instance, "group")["body"], "revision": 1}
    plan = await manager.preview(instance, "group", body)
    await manager.preview(instance, "group", dict(body, confirm=True, preview_id=plan["preview_id"]), save=True)
    request["revision"] = 2
    for invalid in (False, 1, "true"):
        with pytest.raises(CatalogError):
            await manager.coordinate(instance, "group", "reserve", dict(request, confirm=invalid))
    catalog["panel_menu"]["command"] = "!v2menu"
    with pytest.raises(RevisionConflict):
        await manager.coordinate(instance, "group", "reserve", request)
    assert store.scope(instance, "group")["owner"] is None
    catalog["panel_menu"]["command"] = "/v2menu"
    scope = await manager.coordinate(instance, "group", "reserve", request)
    assert scope["can_release"] and scope["revision"] == 2
    request["version"] = scope["version"]
    with pytest.raises(RevisionConflict):
        await manager.coordinate(instance, "group", "release", dict(request, version=True))
    await manager.coordinate(instance, "group", "release", request)
    assert store.get_draft(instance, "group")["revision"] == 2
    with pytest.raises(RevisionConflict):
        await manager.coordinate(instance, "group", "reserve", dict(request, version=0))


async def test_cannot_save_a_check_after_generation_change_or_revoke(services, instance, store):
    manager, refs, _ = services

    async def switched(*args, **kwargs):
        refs[0]["generation"] = "next"
        return {"records": [], "is_end": True}

    manager.native.get_panels = switched
    body = {"version": 0, "revision": 0}
    with pytest.raises(RevisionConflict):
        await manager.coordinate(instance, "group", "reconcile", body)
    assert store.scope(instance, "group")["owner"] is None
    manager.revoke()
    with pytest.raises(PanelStoreError):
        await manager.coordinate(instance, "group", "reconcile", body)


async def reserve_through(manager, instance, draft, revision=0):
    body = {"draft": draft, "revision": revision}
    plan = await manager.preview(instance, "group", body)
    saved = await manager.preview(instance, "group", dict(body, confirm=True, preview_id=plan["preview_id"]), save=True)
    return await manager.coordinate(instance, "group", "reserve", {
        "confirm": True, "version": saved["scope"]["version"], "revision": saved["revision"],
    })


def publish(summary, **fields):
    return {
        "version": summary["version"], "revision": summary["revision"],
        "fingerprint": summary["fingerprint"], "confirm_publish": True, **fields,
    }


def no_writes(manager):
    manager.native.create_panel.assert_not_awaited()
    manager.native.update_panel.assert_not_awaited()
    manager.native.delete_panel.assert_not_awaited()


async def test_missing_status_service_blocks_publishing_but_keeps_the_page_readable(services, instance, draft, store):
    manager, _, _ = services
    manager.extension = SimpleNamespace(routed_catalogs=manager.extension.routed_catalogs)
    view = await manager.load(instance, "group")
    assert view["scope"]["publish_blockers"] == ["legacy_status_unavailable"]
    assert not view["scope"]["panel_writes"] and not view["scope"]["can_publish"]
    reserved = await reserve_through(manager, instance, draft)
    assert reserved["can_publish"] is False and reserved["panel_writes"] is False
    for missing in (AttributeError("panel_status"), NotImplementedError):
        manager.extension = SimpleNamespace(routed_catalogs=manager.native.routed_catalogs, panel_status=AsyncMock(side_effect=missing))
        with pytest.raises(PanelStoreError, match="不支持实时旧托管状态核验"):
            await manager.coordinate(instance, "group", "publish", publish(reserved))
    no_writes(manager)
    assert store.scope(instance, "group")["state"] == "reserved"


@pytest.mark.parametrize("patch", [
    {"scene": "c2c"}, {"panel_writes": "true"}, {"remote_menu_sync": 0},
    {"legacy": {"enabled": 1}}, {"legacy": {"blockers": "pending_write"}}, {"legacy": {"state": ""}},
    {"legacy": None}, {"robot_legacy_blockers": [1]}, {"robot_legacy_migratable": "yes"}, {"extra": True},
])
async def test_incomplete_status_is_rejected_for_reads_and_publishes(services, instance, draft, store, status, patch):
    manager, _, _ = services
    reserved = await reserve_through(manager, instance, draft)
    before = store.scope(instance, "group")
    status.update(patch)
    with pytest.raises(PanelStoreError):
        await manager.load(instance, "group")
    for strict in (False, True):
        with pytest.raises(PanelStoreError):
            await manager._panel_status(instance, "group", strict=strict)
    with pytest.raises(PanelStoreError):
        await manager.coordinate(instance, "group", "publish", publish(reserved))
    no_writes(manager)
    assert store.scope(instance, "group") == before


async def test_status_with_a_missing_legacy_field_is_rejected(services, instance, draft, status):
    manager, _, _ = services
    del status["legacy"]["has_pending"]
    with pytest.raises(PanelStoreError):
        await manager.load(instance, "group")
    summary = manager._summary(instance, "group", 0, {"version": 0, "owner": None})
    assert summary["publish_blockers"] == ["legacy_status_unavailable"]
    assert summary["panel_writes"] is False and summary["can_publish"] is False and summary["has_panel"] is False


async def test_unavailable_status_service_only_blocks_publishes(services, instance, draft):
    manager, _, _ = services
    reserved = await reserve_through(manager, instance, draft)
    assert reserved["can_publish"] and reserved["publish_blockers"] == []
    for code in ("service_stopped", "extension_storage_unavailable"):
        manager.extension.status = refused(code)
        view = await manager.load(instance, "group")
        assert view["scope"]["publish_blockers"] == ["legacy_status_unavailable"]
        assert not view["scope"]["panel_writes"] and not view["scope"]["can_publish"]
        with pytest.raises(RuntimeError, match=code):
            await manager.coordinate(instance, "group", "publish", publish(reserved))
    manager.extension.status = refused("stale_generation")
    with pytest.raises(RuntimeError, match="stale_generation"):
        await manager.load(instance, "group")
    no_writes(manager)


@pytest.mark.parametrize("patch, blockers, error", [
    ({"panel_writes": False}, ["panel_writes_disabled"], PanelWriteDisabled),
    ({"remote_menu_sync": True}, ["remote_menu_sync_enabled"], RevisionConflict),
    ({"robot_legacy_migratable": False, "robot_legacy_blockers": ["unresolved_legacy_op"]},
     ["unresolved_legacy_op"], RevisionConflict),
    ({"robot_legacy_migratable": False, "robot_legacy_blockers": []}, ["legacy_unmigratable"], RevisionConflict),
    ({"robot_legacy_migratable": False, "robot_legacy_blockers": [
        "foreign_owner", "legacy_scope_enabled", "pending_write", "unconfirmed_manual_override", "unresolved_state",
        "unresolved_legacy_op"]},
     ["foreign_owner", "legacy_scope_enabled", "pending_write", "unconfirmed_manual_override",
      "unresolved_legacy_op", "unresolved_state"], RevisionConflict),
    ({"legacy": {"has_panel": True}}, ["legacy_panel_present"], RevisionConflict),
])
async def test_live_gate_blockers_stop_publishing_before_any_qq_write(services, instance, draft, store, status,
                                                                      patch, blockers, error):
    manager, _, _ = services
    if "legacy" in patch:
        patch["legacy"] = {**status["legacy"], **patch["legacy"]}
    reserved = await reserve_through(manager, instance, draft)
    assert reserved["can_publish"] and not reserved["has_panel"]
    before = store.scope(instance, "group")
    status.update(patch)
    view = await manager.load(instance, "group")
    assert view["scope"]["publish_blockers"] == blockers and not view["scope"]["can_publish"]
    assert view["scope"]["panel_writes"] is status["panel_writes"]
    with pytest.raises(error):
        await manager.coordinate(instance, "group", "publish", publish(reserved))
    no_writes(manager)
    assert store.scope(instance, "group") == before
    assert "fixture-private" not in str(view) + str(list(store.db.iterdump()))


async def test_imported_legacy_panel_blocks_publishing_without_remote_writes(services, instance, draft, store,
                                                                             snapshot, status):
    manager, _, _ = services
    previous = {"scope": "group", "target_type": "all", "panel": {"items": [], "remark": "old"}}
    snapshot["managed_panels"]["group"].update(
        state="paused", platform_id=instance.platform_id, panel_id="0009", previous=previous, intent=draft["intent"],
    )
    store.import_snapshot(instance, snapshot)
    reserved = await reserve_through(manager, instance, draft, revision=1)
    assert reserved["publish_blockers"] == ["imported_legacy_panel_present"] and not reserved["can_publish"]
    assert reserved["can_dismiss_legacy"]
    request = {"confirm": True, "version": reserved["version"], "revision": reserved["revision"]}
    status["legacy"]["has_panel"] = True
    with pytest.raises(RevisionConflict, match="旧托管"):
        await manager.coordinate(instance, "group", "dismiss_legacy", request)
    status["legacy"]["has_panel"] = False
    with pytest.raises(RevisionConflict, match="旧快照"):
        await manager.coordinate(instance, "group", "publish", publish(reserved))
    no_writes(manager)
    dismissed = await manager.coordinate(instance, "group", "dismiss_legacy", request)
    assert dismissed["publish_blockers"] == [] and dismissed["can_publish"] and not dismissed["can_dismiss_legacy"]
    assert store.imported_snapshot(instance) == snapshot
    assert "0009" not in str(await manager.load(instance, "group"))


async def test_publish_requires_its_own_confirmation_and_the_reserved_revision(services, instance, draft, store):
    manager, _, _ = services
    reserved = await reserve_through(manager, instance, draft)
    before = store.scope(instance, "group")
    for fields in ({"confirm_publish": False}, {"confirm_publish": "true"}, {"confirm_publish": None}):
        with pytest.raises(CatalogError, match="发布确认"):
            await manager.coordinate(instance, "group", "publish", publish(reserved) | fields)
    for fields in ({"fingerprint": "0" * 64}, {"fingerprint": 1}, {"version": True}, {"version": 0}, {"revision": 0}):
        with pytest.raises(RevisionConflict):
            await manager.coordinate(instance, "group", "publish", publish(reserved) | fields)
    no_writes(manager)
    assert store.scope(instance, "group") == before


async def test_publish_rejects_catalog_or_target_changes_after_reservation(services, instance, draft, catalog, store):
    manager, _, _ = services
    reserved = await reserve_through(manager, instance, draft)
    for change in ({"binding": "c" * 64}, {"version": "v2"}):
        catalog["nodes"][0].update(change) if "binding" in change else catalog.update(change)
        with pytest.raises(RevisionConflict, match="目录、目标或指令来源已变更"):
            await manager.coordinate(instance, "group", "publish", publish(reserved))
        catalog["nodes"][0]["binding"], catalog["version"] = "a" * 64, "v1"
    draft["intent"].update(target_type="specific", targets=["001"])
    await reserve_through(manager, instance, draft, revision=1)
    with pytest.raises(RevisionConflict, match="草稿或预留已变更"):
        await manager.coordinate(instance, "group", "publish", publish(reserved))
    no_writes(manager)
    assert store.scope(instance, "group")["state"] == "reserved"


async def test_publish_rechecks_the_instance_generation_before_sending(services, instance, draft, store):
    manager, refs, _ = services
    reserved = await reserve_through(manager, instance, draft)

    async def switched(*args, **kwargs):
        refs[0]["generation"] = "next"
        return {"records": [], "is_end": True}

    manager.native.get_panels = AsyncMock(side_effect=switched)
    with pytest.raises(RevisionConflict, match="实例已变更"):
        await manager.coordinate(instance, "group", "publish", publish(reserved))
    no_writes(manager)
    assert store.scope(instance, "group")["state"] == "reserved"
