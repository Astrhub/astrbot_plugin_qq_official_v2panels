import copy

import pytest

from astrbot_plugin_qq_official_v2panels.catalog import (
    CatalogError, MENU_ID, build_plan, check_draft, project_catalog,
)


def test_preview_reserves_last_slot_and_shortens_only_description(catalog, draft):
    catalog["nodes"][0].update(command="字" * 7, description="字" * 16 + "\n其余")
    draft["selection"]["selected"].insert(0, MENU_ID)
    plan = build_plan([project_catalog(catalog, "group")], draft)
    assert [row["id"] for row in plan["items"]] == ["help", MENU_ID]
    assert plan["items"][0]["desc"] == "字" * 15
    assert plan["bindings"] == {"help": "a" * 64}
    catalog["nodes"][0]["command"] += "x"
    with pytest.raises(CatalogError, match="14"):
        build_plan([project_catalog(catalog, "group")], draft)
    draft["intent"]["menu_only"] = True
    plan = build_plan([project_catalog(catalog, "group")], draft)
    assert len(plan["items"]) == 1 and not plan["bindings"]


@pytest.mark.parametrize("change", ["missing", "disabled", "prefix", "source", "menu"])
def test_all_routes_must_agree(catalog, draft, change):
    first = project_catalog(catalog, "group")
    other = copy.deepcopy(first)
    node = other["nodes"]["help"]
    if change == "missing":
        del other["nodes"]["help"]
    elif change == "disabled":
        node["enabled"] = False
    elif change == "source":
        node["binding"] = "b" * 64
    elif change == "menu":
        other["nodes"][MENU_ID]["command"] = "!v2menu"
    else:
        node["command"] = "!help"
    with pytest.raises(CatalogError):
        build_plan([first, other], draft)


def test_default_selection_counts_menu_in_limit(catalog, draft):
    draft["selection"] = {"mode": "default", "selected": []}
    node = catalog["nodes"][0]
    catalog["nodes"] = [dict(node, id=str(i), command=str(i)) for i in range(20)]
    with pytest.raises(CatalogError, match="20"):
        build_plan([project_catalog(catalog, "group")], draft)
    catalog["nodes"].pop()
    assert len(build_plan([project_catalog(catalog, "group")], draft)["items"]) == 20


@pytest.mark.parametrize("targets", [[], [123], [""], ["a", "a"], [str(i) for i in range(21)]])
def test_invalid_target_lists(draft, targets):
    draft["intent"].update(target_type="specific", targets=targets)
    with pytest.raises(CatalogError):
        check_draft("group", draft)


@pytest.mark.parametrize("scene", ["channel", "dm"])
def test_non_chat_scenes_are_global_only(draft, scene):
    draft["intent"].update(target_type="specific", targets=["abc"])
    with pytest.raises(CatalogError):
        check_draft(scene, draft)
