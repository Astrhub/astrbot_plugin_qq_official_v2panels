"""Keep host imports and runtime data inside the disposable sandbox."""

import os

import pytest

from astrbot_plugin_qq_official_v2panels.catalog import SCENES, default_intent
from astrbot_plugin_qq_official_v2panels.store import Instance, PanelStore

if os.environ.get("V2_TEST_SANDBOX") != "1" or os.environ.get("ASTRBOT_ROOT") != "/work":
    raise RuntimeError("Run bash scripts/test-isolated.sh")


@pytest.fixture
def instance():
    return Instance("qq-test", "app-one", "production", "generation-one")


@pytest.fixture
def store(tmp_path):
    store = PanelStore(tmp_path / "panels.sqlite3")
    yield store
    store.close()


@pytest.fixture
def draft():
    return {
        "selection": {"mode": "custom", "selected": ["help"]},
        "intent": default_intent(),
    }


@pytest.fixture
def snapshot(instance):
    def selections():
        return {scene: {"mode": "custom", "selected": ["help"]} for scene in SCENES}

    return {
        "schema_version": 1,
        "platform_id": instance.platform_id,
        "identity": instance.identity,
        "migratable": True,
        "remote_menu_sync": False,
        "settings": {
            "revision": 3,
            "applied_revision": 2,
            "draft_panels": selections(),
            "applied_panels": selections(),
        },
        "command_bindings": {"help": "a" * 64},
        "managed_panels": {
            scene: {
                "state": "not_managed", "enabled": False, "platform_id": None,
                "panel_id": None, "intent": None, "previous": None,
                "has_pending": False, "pending_op_id": None, "has_manual": False,
                "manual_op_id": None, "fingerprint": None, "checked": None,
                "migratable": True, "blockers": [],
            }
            for scene in SCENES
        },
    }


@pytest.fixture
def catalog():
    return {
        "scene": "group", "version": "v1",
        "panel_menu": {
            "id": "qq-v2-panel-menu", "kind": "panel_menu", "scene": "group",
            "executable": False, "enabled": True, "command": "/v2menu", "description": "菜单",
        },
        "nodes": [{
            "id": "help", "command": "/help", "description": "帮助", "enabled": True,
            "system": True, "binding": "a" * 64,
        }],
    }


@pytest.fixture
def status():
    return {
        "scene": "group", "panel_writes": True, "remote_menu_sync": False,
        "legacy": {
            "state": "not_managed", "enabled": False, "foreign_owner": False, "has_panel": False,
            "has_pending": False, "has_manual": False, "migratable": True, "blockers": [],
        },
        "robot_legacy_migratable": True, "robot_legacy_blockers": [],
    }
