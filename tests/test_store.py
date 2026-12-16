from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from astrbot_plugin_qq_official_v2panels.migration import SnapshotRejected, parse_snapshot
from astrbot_plugin_qq_official_v2panels.store import PanelStore, PanelStoreError, RevisionConflict


@pytest.mark.parametrize("patch", [
    {"state": "unknown"}, {"state": "writing"}, {"enabled": True}, {"enabled": 0},
    {"has_pending": True}, {"pending_op_id": "a"}, {"has_manual": True},
    {"manual_op_id": "a"}, {"platform_id": "other"}, {"blockers": ["pending_write"]},
    {"previous": {"owner_token": "fixture"}}, {"state": "synced"},
])
def test_scene_flags_override_migratable_hint(store, instance, snapshot, patch):
    snapshot["managed_panels"]["dm"].update(patch)
    with pytest.raises(SnapshotRejected):
        store.import_snapshot(instance, snapshot)
    assert store.imported_snapshot(instance) is None
    assert store.get_draft(instance, "group")["revision"] == 0


@pytest.mark.parametrize("patch", [
    {"schema_version": True}, {"owner_token": "fixture"}, {"platform_id": "other"},
    {"identity": {"appid": "other", "environment": "production"}},
    {"identity": {"appid": "app-one", "environment": "sandbox"}},
    {"settings": {"draft_panels": None}}, {"migratable": False},
])
def test_snapshot_matches_live_instance_and_exact_schema(store, instance, snapshot, patch):
    with pytest.raises(SnapshotRejected):
        store.import_snapshot(instance, snapshot | patch)
    assert store.imported_snapshot(instance) is None


def test_malformed_snapshot_fails_cleanly(store, instance, snapshot):
    with pytest.raises(SnapshotRejected):
        store.import_snapshot(instance, [])
    with pytest.raises(SnapshotRejected):
        parse_snapshot('{"x":1,"x":2}')
    snapshot["settings"]["draft_panels"] = []
    with pytest.raises(SnapshotRejected):
        store.import_snapshot(instance, snapshot)


def test_migration_retains_baseline_without_activating_bindings(store, instance, snapshot):
    intent = {"target_type": "specific", "targets": ["001"], "menu_only": False}
    snapshot["managed_panels"]["group"].update(
        state="synced", platform_id=instance.platform_id, panel_id="0003", intent=intent,
        previous={"scope": "group", "target_type": "specific", "group_openids": ["001"],
                  "panel": {"items": [], "remark": "astrbot-v2:fixture"}},
    )
    assert store.import_snapshot(instance, snapshot)["remote_claimed"] is False
    draft = store.get_draft(instance, "group")
    assert draft["body"]["intent"] == intent
    assert not draft["bindings"]
    assert store.imported_snapshot(instance) == snapshot
    with pytest.raises(RevisionConflict):
        store.import_snapshot(instance, snapshot)
    for other in (replace(instance, appid="app-two"), replace(instance, environment="sandbox"),
                  replace(instance, platform_id="qq-other")):
        assert store.imported_snapshot(other) is None
        assert store.get_draft(other, "group")["revision"] == 0
    assert store.get_draft(replace(instance, generation="new"), "group") == draft


def test_migration_never_overwrites_a_local_draft(store, instance, snapshot, draft):
    store.save_draft(instance, "dm", draft, {}, 0)
    with pytest.raises(RevisionConflict):
        store.import_snapshot(instance, snapshot)
    assert store.get_draft(instance, "group")["revision"] == 0
    assert store.get_draft(instance, "dm")["body"] == draft
    assert store.imported_snapshot(instance) is None


def test_two_connections_cannot_save_the_same_revision(tmp_path, store, instance, draft):
    barrier = Barrier(2)

    def edit():
        local = PanelStore(tmp_path / "panels.sqlite3")
        try:
            barrier.wait(timeout=5)
            return local.save_draft(instance, "group", draft, {}, 0)
        except RevisionConflict:
            return "conflict"
        finally:
            local.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(edit) for _ in range(2)]
        assert {future.result() for future in futures} == {1, "conflict"}
    assert store.get_draft(instance, "group")["revision"] == 1


def test_dismiss_legacy_snapshot_keeps_raw_record_and_closed_store_rejects(store, instance, snapshot):
    intent = {"target_type": "all", "targets": [], "menu_only": False}
    previous = {"scope": "group", "target_type": "all", "panel": {"items": [], "remark": "old"}}
    snapshot["managed_panels"]["group"].update(
        state="paused", platform_id=instance.platform_id, panel_id="0009", previous=previous, intent=intent,
    )
    store.import_snapshot(instance, snapshot)
    assert store.has_active_legacy_snapshot(instance, "group")
    store.dismiss_legacy_snapshot(instance, "group")
    assert not store.has_active_legacy_snapshot(instance, "group")
    assert store.imported_snapshot(instance) == snapshot
    store.close()
    with pytest.raises(PanelStoreError):
        store.imported_snapshot(instance)
