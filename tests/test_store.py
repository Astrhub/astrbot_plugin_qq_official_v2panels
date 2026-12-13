import pytest

from astrbot_plugin_qq_official_v2panels.store import (
    PanelStore,
    RevisionConflict,
    SnapshotRejected,
)


def snapshot(migratable=True, blockers=None):
    blockers = blockers or []
    return {
        "schema_version": 1,
        "platform_id": "qq-test",
        "identity": {"appid": "appid", "environment": "production"},
        "migratable": migratable,
        "settings": {
            "revision": 3,
            "draft_panels": {
                scene: {"mode": "custom", "selected": ["help"]}
                for scene in ("group", "c2c", "channel", "dm")
            },
            "applied_panels": {},
        },
        "command_bindings": {"help": "binding"},
        "managed_panels": {
            scene: {
                "migratable": not blockers,
                "blockers": list(blockers),
                "previous": {"panel_id": "old"},
            }
            for scene in ("group", "c2c", "channel", "dm")
        },
    }


def test_drafts_use_optimistic_revisions_and_catalogs_are_local(tmp_path):
    store = PanelStore(tmp_path / "panels.sqlite3")
    try:
        assert store.get_draft("qq-test", "group")["revision"] == 0
        store.save_catalog("qq-test", "group", {"scene": "group", "nodes": []})
        assert store.get_catalog("qq-test", "group")["nodes"] == []
        revision = store.save_draft(
            "qq-test", "group", {"items": ["help"]}, expected_revision=0
        )
        assert revision == 1
        with pytest.raises(RevisionConflict):
            store.save_draft(
                "qq-test", "group", {"items": ["other"]}, expected_revision=0
            )
    finally:
        store.close()


def test_import_rejects_unresolved_snapshot_without_writing(tmp_path):
    store = PanelStore(tmp_path / "panels.sqlite3")
    try:
        with pytest.raises(SnapshotRejected, match="scene_not_migratable:group"):
            store.import_snapshot(snapshot(blockers=["pending_write"]))
        assert store.imported_snapshot("qq-test") is None
        assert store.get_draft("qq-test", "group")["revision"] == 0
    finally:
        store.close()


def test_import_preserves_previous_state_without_claiming_remote_panel(tmp_path):
    store = PanelStore(tmp_path / "panels.sqlite3")
    try:
        result = store.import_snapshot(snapshot())
        assert result["remote_claimed"] is False
        assert store.get_draft("qq-test", "group")["revision"] == 3
        assert store.get_bindings("qq-test") == {"help": "binding"}
        ownership = store.ownership("qq-test", "group")
        assert ownership["state"] == "not_managed"
        assert ownership["enabled"] is False
        assert ownership["panel_id"] is None
        assert ownership["previous"] == {"panel_id": "old"}
    finally:
        store.close()


def test_import_rejects_credentials_even_when_the_shape_is_valid(tmp_path):
    store = PanelStore(tmp_path / "panels.sqlite3")
    data = snapshot()
    data["owner_token"] = "never-store"
    try:
        with pytest.raises(SnapshotRejected, match="sensitive_field"):
            store.import_snapshot(data)
    finally:
        store.close()


def test_non_object_snapshot_is_rejected(tmp_path):
    store = PanelStore(tmp_path / "panels.sqlite3")
    try:
        with pytest.raises(SnapshotRejected, match="snapshot_invalid"):
            store.import_snapshot([])
    finally:
        store.close()
