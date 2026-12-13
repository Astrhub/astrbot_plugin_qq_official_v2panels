import pytest

from astrbot_plugin_qq_official_v2panels.catalog import (
    CatalogError,
    build_plan,
    preview_plan,
)


def routed():
    primary = {
        "scene": "group",
        "version": "v1",
        "nodes": [
            {
                "id": "help",
                "command": "help",
                "description": "帮助",
                "binding": "b-help",
                "enabled": True,
            },
            {
                "id": "panel",
                "command": "v2menu",
                "description": "菜单",
                "kind": "panel_menu",
                "enabled": True,
            },
        ],
    }
    variant = {
        "scene": "group",
        "version": "v2",
        "nodes": [
            {
                "id": "help",
                "command": "help",
                "description": "帮助",
                "binding": "b-help",
                "enabled": True,
            },
            {
                "id": "panel",
                "command": "v2menu",
                "description": "菜单",
                "kind": "panel_menu",
                "enabled": True,
            },
        ],
    }
    return {"scene": "group", "primary": primary, "variants": [primary, variant]}


def test_build_plan_is_local_and_fingerprinted():
    plan = build_plan(routed(), ["help"], target_type="specific", targets=["group-1"])

    assert plan["scene"] == "group"
    assert plan["targets"] == ["group-1"]
    assert plan["catalog_versions"] == ["v1", "v2"]
    assert len(plan["fingerprint"]) == 64
    assert preview_plan(plan)["items"] == [
        {
            "id": "help",
            "command": "help",
            "description": "帮助",
            "enabled": True,
        }
    ]


def test_panel_menu_requires_explicit_menu_only():
    with pytest.raises(CatalogError, match="menu_only_required:panel"):
        build_plan(routed(), ["panel"])

    plan = build_plan(routed(), ["panel"], menu_only=True)
    assert plan["menu_only"] is True


def test_conflicting_bindings_and_target_shapes_are_rejected():
    changed = routed()
    changed["variants"][1]["nodes"][0]["binding"] = "changed"
    with pytest.raises(CatalogError, match="catalog_conflict:help"):
        build_plan(changed, ["help"])

    with pytest.raises(CatalogError, match="targets_not_allowed"):
        build_plan(routed(), ["help"], targets=["group-1"])

    with pytest.raises(CatalogError, match="targets_duplicate"):
        build_plan(
            routed(), ["help"], target_type="specific", targets=["group-1", "group-1"]
        )
