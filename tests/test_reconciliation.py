import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_qq_official_v2panels.catalog import build_plan, digest, project_catalog
from astrbot_plugin_qq_official_v2panels.manager import PanelManager
from astrbot_plugin_qq_official_v2panels.reconciliation import begin_operation, reservation
from astrbot_plugin_qq_official_v2panels.store import PanelStore, PanelStoreError, RevisionConflict


def reserve(store, instance, draft, catalog):
    plan = build_plan([project_catalog(catalog, "group")], draft)
    before = store.scope(instance, "group")
    old = store.get_draft(instance, "group")["revision"]
    revision = store.save_draft(instance, "group", draft, plan["bindings"], old, fingerprint=digest(plan))
    changes = reservation("group", store.get_draft(instance, "group"), plan, before)
    return store.save_scope(instance, "group", before, changes, draft_revision=revision)


@pytest.fixture
def manager(instance, store):
    config = {"platform": [{"id": instance.platform_id, "type": "qq_official_v2",
                            "appid": instance.appid, "enable": True}]}
    native = SimpleNamespace(
        list_instances=AsyncMock(return_value=[{"platform_id": instance.platform_id, "generation": instance.generation}]),
        extension_status=AsyncMock(), get_panel=AsyncMock(), get_panels=AsyncMock(),
    )
    return PanelManager(store, SimpleNamespace(get_config=lambda: config), native, None, "fixture-private")


def query(manager, instance, state, action="reconcile", revision=1):
    return manager.coordinate(instance, "group", action, {
        "version": state["version"], "revision": revision, "confirm": True,
    })


@pytest.fixture
def pending(store, instance, draft, catalog, manager):
    draft["intent"].update(target_type="specific", targets=["002", "001"])
    reserved = reserve(store, instance, draft, catalog)
    state = begin_operation(store, instance, "group", reserved)
    manager.native.extension_status.return_value = {
        **state["pending"], "state": "succeeded", "context": {"method": "POST", "path": "/v2/panels"},
        "result": {"state": "succeeded", "panel_id": "0001"}, "error": None,
    }
    detail = deepcopy(state["canonical"])
    detail.update(panel_id="0001", group_openids=["002", "001"], user_openids=[], version=1)
    for item in detail["panel"]["items"]:
        item.pop("only_admin")
    manager.native.get_panel.return_value = detail
    return state


@pytest.mark.parametrize("patch", [
    {"state": status} for status in ("reserved", "in_flight", "unknown", "history_evicted", "partial")
] + [
    {"op_id": "wrong"}, {"kind": "update_panel"}, {"context": {"method": "POST", "path": "/v2/menu"}},
    {"result": {}}, {"result": {"state": "succeeded", "panel_id": 1}},
    {"result": {"state": "succeeded", "panel_id": ".."}}, {"state": "rejected", "context": None},
    {"state": "not_sent"}, {"error": {"code": "unexpected"}},
])
async def test_uncertain_receipt_never_claims_an_identical_panel(manager, instance, store, pending, patch):
    manager.native.extension_status.return_value.update(patch)
    summary = await query(manager, instance, pending)
    assert summary["state"] == ("partial" if patch.get("state") == "partial" else "unknown")
    assert not summary["can_release"] and not summary["can_reserve"]
    manager.native.extension_status.assert_awaited_once_with({
        "platform_id": instance.platform_id, "generation": instance.generation, "owner_token": "fixture-private",
    }, pending["pending"]["op_id"])
    manager.native.get_panel.assert_not_awaited()
    manager.native.get_panels.assert_not_awaited()
    state = store.scope(instance, "group")
    assert state["pending"] == pending["pending"] and state["previous"] is None
    for action in ("release", "reserve"):
        with pytest.raises(RevisionConflict):
            await query(manager, instance, state, action)
    with pytest.raises(RevisionConflict):
        begin_operation(store, instance, "group", state)
    assert "fixture-private" not in str(list(store.db.iterdump()))


@pytest.mark.parametrize("change", ["id", "scope", "targets", "duplicate", "item", "order", "flag", "new_field", "missing"])
async def test_success_requires_matching_detail(manager, instance, store, pending, change):
    detail = manager.native.get_panel.return_value
    items = detail["panel"]["items"]
    if change == "id":
        detail["panel_id"] = "1"
    elif change == "scope":
        detail["scope"] = "c2c"
    elif change == "targets":
        detail["group_openids"] = ["001"]
    elif change == "duplicate":
        detail["group_openids"].append("001")
    elif change == "item":
        items[0]["name"] = "/changed"
    elif change == "order":
        items.reverse()
    elif change == "flag":
        items[0]["only_admin"] = 0
    elif change == "new_field":
        detail["panel"]["extra"] = "unexpected"
    else:
        error = RuntimeError("missing")
        error.business_code = 40030006
        manager.native.get_panel.side_effect = error
    summary = await query(manager, instance, pending)
    assert summary["state"] == "panel_drift" and not summary["can_release"]
    state = store.scope(instance, "group")
    assert state["pending"] == pending["pending"] and state["panel_id"] is None
    assert state["canonical"] == pending["canonical"] and state["previous"] is None


async def test_verified_create_then_update_preserves_baseline(manager, store, instance, draft, catalog, pending):
    summary = await query(manager, instance, pending)
    assert summary["state"] == "synced" and not summary["can_release"]
    original = store.scope(instance, "group")
    assert original["panel_id"] == "0001" and original["previous"] == pending["canonical"]
    detail = manager.native.get_panel.return_value
    detail["panel"]["remark"] = "manual override"
    mismatch = await query(manager, instance, original)
    assert mismatch["state"] == "panel_drift" and not mismatch["can_reserve"]
    detail["panel"]["remark"] = original["previous"]["panel"]["remark"]
    assert (await query(manager, instance, mismatch))["state"] == "synced"
    draft["intent"]["menu_only"] = True
    updated = reserve(store, instance, draft, catalog)
    assert updated["previous"] == original["previous"] != updated["canonical"]
    attempt = begin_operation(store, instance, "group", updated)
    report = manager.native.extension_status.return_value
    report.update(attempt["pending"], result={"state": "succeeded", "version": 2},
                  context={"method": "PUT", "path": "/v2/panels/other"})
    detail.update(deepcopy(updated["canonical"]))
    other = await query(manager, instance, attempt, revision=2)
    assert other["state"] == "unknown"
    report["context"]["path"] = "/v2/panels/0001"
    wrong_version = await query(manager, instance, other, revision=2)
    assert wrong_version["state"] == "panel_drift"
    assert store.scope(instance, "group")["previous"] == original["previous"]
    detail["version"] = 2
    result = await query(manager, instance, wrong_version, revision=2)
    assert result["state"] == "synced" and result["operation_id"] is None
    assert store.scope(instance, "group")["previous"] == updated["canonical"]


@pytest.mark.parametrize("outcome", ["not_sent", "rejected"])
async def test_proven_failure_never_replays(manager, instance, store, pending, outcome):
    manager.native.extension_status.return_value.update(
        state=outcome, result=None, error={"retry_after": "60", "message": "private text"},
    )
    now = time.time()
    result = await query(manager, instance, pending)
    assert result["state"] == "failed" and result["error"] == outcome and not result["operation_id"]
    if outcome == "not_sent":
        assert result["retry_at"] >= now + 60 and not result["can_reserve"]
    else:
        assert result["retry_at"] is None and result["can_reserve"]
    assert "private text" not in str(list(store.db.iterdump()))
    manager.native.get_panel.assert_not_awaited()


async def test_failed_update_stays_failed_after_drift_clears(manager, store, instance, draft, catalog, pending):
    await query(manager, instance, pending)
    draft["intent"]["menu_only"] = True
    updated = reserve(store, instance, draft, catalog)
    attempt = begin_operation(store, instance, "group", updated)
    manager.native.extension_status.return_value.update(
        attempt["pending"], state="rejected", result=None, context={"method": "PUT", "path": "/v2/panels/0001"},
    )
    failed = await query(manager, instance, attempt, revision=2)
    assert failed["state"] == "failed"
    panel = manager.native.get_panel.return_value["panel"]
    remark = panel["remark"]
    panel["remark"] = "different"
    drift = await query(manager, instance, failed, revision=2)
    assert drift["state"] == "panel_drift"
    panel["remark"] = remark
    recovered = await query(manager, instance, drift, revision=2)
    assert recovered["state"] == "failed" and recovered["error"] == "rejected"
    with pytest.raises(RevisionConflict):
        begin_operation(store, instance, "group", store.scope(instance, "group"))


async def test_missing_receipt_and_failed_lookup_do_not_clear_pending(manager, instance, store, pending):
    error = RuntimeError("no operation")
    error.code = "operation_not_found"
    manager.native.extension_status.side_effect = error
    unknown = await query(manager, instance, pending)
    assert unknown["state"] == "unknown" and unknown["operation_id"] == pending["pending"]["op_id"]
    before = store.scope(instance, "group")
    manager.native.extension_status.side_effect = None
    manager.native.get_panel.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await query(manager, instance, unknown)
    assert store.scope(instance, "group") == before


async def test_foreign_instance_cannot_view_or_modify_an_attempt(manager, instance, pending, store):
    other = replace(instance, platform_id="another")
    for action in ("reconcile", "reserve", "release"):
        with pytest.raises(RevisionConflict):
            await query(manager, other, pending, action, revision=0)
    assert manager._summary(other, "group", 0, pending) == {
        "state": "foreign_owner", "version": pending["version"],
    }
    manager.native.extension_status.assert_not_awaited()
    assert store.scope(instance, "group") == pending


async def test_cancelled_check_preserves_pending_and_frees_robot(manager, store, instance, pending):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        entered.set()
        await finish.wait()

    manager.native.get_panel.side_effect = hold
    task = asyncio.create_task(query(manager, instance, pending))
    await asyncio.wait_for(entered.wait(), 1)
    with pytest.raises(RevisionConflict, match="正在核对"):
        await manager.coordinate(instance, "dm", "reconcile", {"version": 0, "revision": 0})
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.scope(instance, "group") == pending
    manager.native.get_panel.side_effect = None
    assert (await query(manager, instance, pending))["state"] == "synced"


async def test_stale_read_cannot_replace_newer_state(manager, instance, store, pending, tmp_path):
    async def competing_change(*args):
        other = PanelStore(tmp_path / "panels.sqlite3")
        try:
            other.save_scope(instance, "group", pending, {"state": "partial"})
        finally:
            other.close()
        return manager.native.get_panel.return_value

    manager.native.get_panel.side_effect = competing_change
    with pytest.raises(RevisionConflict):
        await query(manager, instance, pending)
    assert store.scope(instance, "group")["state"] == "partial"


@pytest.mark.parametrize("last", [
    {"records": [], "is_end": False, "next_cursor": "same"},
    {"records": [], "is_end": 1}, {"records": [], "is_end": True, "next_cursor": "wrong"},
    {"records": [{"panel_id": "first", "scope": "group"}], "is_end": True},
    {"records": [{"panel_id": "second", "scope": "dm"}], "is_end": True},
])
async def test_incomplete_inventory_never_reports_a_count(manager, store, instance, last):
    manager.native.get_panels.side_effect = [
        {"records": [{"panel_id": "first", "scope": "group"}], "is_end": False, "next_cursor": "same"}, last,
    ]
    with pytest.raises(PanelStoreError):
        await query(manager, instance, {"version": 0}, revision=0)
    assert store.scope(instance, "group") == {"version": 0, "owner": None}


async def test_old_panel_compared_but_never_adopted(manager, instance, store, snapshot, draft, catalog):
    previous = {"scope": "group", "target_type": "all", "panel": {"items": [], "remark": "old"}}
    snapshot["managed_panels"]["group"].update(
        state="paused", platform_id=instance.platform_id, panel_id="0001", previous=previous, intent=draft["intent"],
    )
    store.import_snapshot(instance, snapshot)
    manager.native.get_panel.return_value = deepcopy(previous) | {"panel_id": "0001"}
    empty = store.scope(instance, "group")
    assert (await query(manager, instance, empty))["observation"] == "snapshot_match"
    assert store.scope(instance, "group") == empty
    reserved = reserve(store, instance, draft, catalog)
    manager.native.get_panel.return_value["panel"]["remark"] = "changed"
    result = await query(manager, instance, reserved, revision=2)
    assert result["observation"] == "snapshot_drift"
    state = store.scope(instance, "group")
    assert state["previous"] is None and state["panel_id"] is None
    with pytest.raises(RevisionConflict):
        begin_operation(store, instance, "group", state)


def test_robot_ownership_survives_reopen_and_release_has_a_version(tmp_path, store, instance, draft, catalog):
    other = replace(instance, platform_id="second")
    barrier = Barrier(2)
    plan = build_plan([project_catalog(catalog, "group")], draft)

    def claim(actor):
        local = PanelStore(tmp_path / "panels.sqlite3")
        try:
            local.save_draft(actor, "group", draft, plan["bindings"], 0, fingerprint=digest(plan))
            empty = local.scope(actor, "group")
            changes = reservation("group", local.get_draft(actor, "group"), plan, empty)
            barrier.wait(timeout=5)
            return local.save_scope(actor, "group", empty, changes, draft_revision=1)["owner"]
        except RevisionConflict:
            return None
        finally:
            local.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(filter(None, pool.map(claim, (instance, other))))
    assert len(winners) == 1
    owner, loser = (instance, other) if winners[0] == instance.platform_id else (other, instance)
    state = store.scope(replace(owner, generation="next"), "group")
    assert state["owner"] == owner.platform_id
    assert store.scope(owner, "dm")["owner"] is None
    assert store.scope(replace(owner, appid="different"), "group")["owner"] is None
    assert store.scope(replace(owner, environment="sandbox"), "group")["owner"] is None
    with pytest.raises(RevisionConflict):
        store.save_scope(loser, "group", state, None)
    released = store.save_scope(owner, "group", state, None)
    assert released == {"version": 2, "owner": None}
    with pytest.raises(RevisionConflict):
        store.save_scope(loser, "group", {"version": 0, "owner": None}, {"state": "reserved"})
