import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_qq_official_v2panels.catalog import SCENES, build_plan, digest, project_catalog
from astrbot_plugin_qq_official_v2panels.manager import PanelManager
from astrbot_plugin_qq_official_v2panels.reconciliation import _retry_at, begin_operation, reservation, robot_panel_count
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


def adapter_error(code, phase="not_sent", operation_id=None):
    error = RuntimeError(code)
    error.code, error.phase, error.operation_id = code, phase, operation_id
    return error


def detail_of(canonical, panel_id, version=1):
    detail = deepcopy(canonical)
    detail.update(panel_id=panel_id, version=version)
    for item in detail["panel"]["items"]:
        item.pop("only_admin")
    return detail


def ledger(op_id, kind, state, context, result=None, error=None):
    return {"op_id": op_id, "kind": kind, "state": state, "context": context, "result": result, "error": error}


@pytest.fixture
def publisher(store, instance, draft, catalog, status):
    config = {"platform": [{"id": instance.platform_id, "type": "qq_official_v2",
                            "appid": instance.appid, "enable": True}]}

    class Extension:
        async def routed_catalogs(self, ref, scene):
            return {"scene": scene, "primary": catalog, "variants": [catalog]}

        async def observed_targets(self, ref, scene, targets):
            return {"observed": targets, "missing": []}

        async def command_catalog(self, ref, scene, options):
            return catalog

        async def panel_status(self, ref, scene):
            if isinstance(status, Exception):
                raise status
            return status

    native = SimpleNamespace(
        list_instances=AsyncMock(return_value=[{"platform_id": instance.platform_id, "generation": instance.generation}]),
        extension_status=AsyncMock(), get_panel=AsyncMock(),
        get_panels=AsyncMock(return_value={"records": [], "is_end": True}),
        create_panel=AsyncMock(), update_panel=AsyncMock(), delete_panel=AsyncMock(),
    )
    return PanelManager(store, SimpleNamespace(get_config=lambda: config), native, Extension(), "fixture-private")


def publish(manager, instance, state, revision=1, **fields):
    return manager.coordinate(instance, "group", "publish", {
        "version": state["version"], "revision": revision, "fingerprint": state["fingerprint"],
        "confirm_publish": True, **fields,
    })


def remote_create(native, canonical, panel_id="0001", detail=None):
    """Make the fake adapter ledger and QQ agree on one created panel."""
    detail = detail_of(canonical, panel_id) if detail is None else detail

    async def create(ref, scene, panel, **kwargs):
        op_id = kwargs["operation_id"]
        native.extension_status.return_value = ledger(
            op_id, "create_panel", "succeeded", {"method": "POST", "path": "/v2/panels"},
            {"state": "succeeded", "panel_id": panel_id},
        )
        native.get_panel.return_value = detail
        return {"panel_id": panel_id}

    native.create_panel.side_effect = create


def remote_update(native, canonical, panel_id="0001", version=2):
    async def update(ref, target, panel, **kwargs):
        native.extension_status.return_value = ledger(
            kwargs["operation_id"], "update_panel", "succeeded",
            {"method": "PUT", "path": "/v2/panels/" + panel_id}, {"state": "succeeded", "version": version},
        )
        native.get_panel.return_value = detail_of(canonical, panel_id, version)
        return {"version": version}

    native.update_panel.side_effect = update


def listing(native, per_scene):
    native.get_panels.side_effect = lambda ref, scene, cursor=None, limit=None: {
        "records": [{"scope": scene, "panel_id": f"{scene}-{index}"} for index in range(per_scene[scene])],
        "is_end": True,
    }


async def test_create_counts_every_scene_before_sending(publisher, instance, store, draft, catalog):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native
    remote_create(native, reserved["canonical"])
    full = {scene: 5 for scene in SCENES}
    listing(native, full)
    with pytest.raises(RevisionConflict, match="20 个上限"):
        await publish(publisher, instance, reserved)
    native.create_panel.assert_not_awaited()
    native.delete_panel.assert_not_awaited()
    assert store.scope(instance, "group") == reserved
    assert {call.args[1] for call in native.get_panels.await_args_list} == set(SCENES)
    native.get_panels.reset_mock()
    listing(native, {**full, "group": 4})
    summary = await publish(publisher, instance, reserved)
    assert summary["state"] == "synced" and native.create_panel.await_count == 1
    native.get_panels.assert_any_await({"platform_id": instance.platform_id, "generation": instance.generation,
                                        "owner_token": "fixture-private"}, "dm", cursor=None, limit=50)


async def test_robot_panel_count_rejects_duplicates_and_excess(publisher):
    native = publisher.native
    native.get_panels.side_effect = lambda ref, scene, cursor=None, limit=None: {
        "records": [{"scope": scene, "panel_id": "shared"}], "is_end": True,
    }
    with pytest.raises(PanelStoreError, match="重复"):
        await robot_panel_count(native, {})
    listing(native, {scene: 51 for scene in SCENES})
    with pytest.raises(PanelStoreError, match="安全上限"):
        await robot_panel_count(native, {})
    listing(native, {"group": 2, "c2c": 1, "channel": 1, "dm": 0})
    assert await robot_panel_count(native, {}) == 4


async def test_publish_create_settles_through_ledger_and_detail(publisher, instance, store, draft, catalog):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native
    remote_create(native, reserved["canonical"])
    summary = await publish(publisher, instance, reserved)
    assert summary["state"] == "synced" and summary["has_panel"] and summary["operation_id"] is None
    assert not any(summary[key] for key in ("can_publish", "can_reserve", "can_release"))
    assert summary["checked"] and summary["error"] is None and summary["retry_at"] is None
    state = store.scope(instance, "group")
    assert state["panel_id"] == "0001" and state["previous"] == reserved["canonical"]
    assert state["pending"] is None and state["state"] == "synced"
    op_id = native.create_panel.await_args.kwargs["operation_id"]
    ref = {"platform_id": instance.platform_id, "generation": instance.generation, "owner_token": "fixture-private"}
    native.create_panel.assert_awaited_once_with(
        ref, "group", reserved["canonical"]["panel"], target_type="all", operation_id=op_id,
    )
    native.extension_status.assert_awaited_once_with(ref, op_id)
    native.get_panel.assert_awaited_once_with(ref, "0001")
    assert native.get_panels.await_count == len(SCENES)
    assert "fixture-private" not in str(list(store.db.iterdump())) + str(summary)
    with pytest.raises(RevisionConflict, match="请先预留当前草稿"):
        await publish(publisher, instance, state)


async def test_publish_passes_specific_targets_only_to_the_matching_scene(publisher, instance, store, draft, catalog):
    draft["intent"].update(target_type="specific", targets=["002", "001"])
    reserved = reserve(store, instance, draft, catalog)
    remote_create(publisher.native, reserved["canonical"])
    assert (await publish(publisher, instance, reserved))["state"] == "synced"
    assert publisher.native.create_panel.await_args.kwargs["group_openids"] == ["001", "002"]
    assert "user_openids" not in publisher.native.create_panel.await_args.kwargs
    detail = publisher.native.get_panel.return_value
    assert detail["group_openids"] == ["001", "002"]


async def test_created_panel_that_differs_from_the_record_pauses_with_pending(publisher, instance, store, draft,
                                                                              catalog):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native
    drifted = detail_of(reserved["canonical"], "0001")
    drifted["panel"]["remark"] = "manual override"
    remote_create(native, reserved["canonical"], detail=drifted)
    summary = await publish(publisher, instance, reserved)
    assert summary["state"] == "panel_drift" and summary["error"] == "panel_drift"
    op_id = native.create_panel.await_args.kwargs["operation_id"]
    assert summary["operation_id"] == op_id and not summary["has_panel"]
    assert not any(summary[key] for key in ("can_publish", "can_reserve", "can_release"))
    state = store.scope(instance, "group")
    assert state["pending"] == {"op_id": op_id, "kind": "create_panel"} and state["panel_id"] is None
    assert state["previous"] is None and state["canonical"] == reserved["canonical"]
    with pytest.raises(RevisionConflict):
        begin_operation(store, instance, "group", state)
    native.get_panel.return_value = detail_of(reserved["canonical"], "0001")
    checked = await query(publisher, instance, state)
    assert checked["state"] == "synced" and checked["operation_id"] is None
    assert native.create_panel.await_count == 1
    assert "manual override" not in str(list(store.db.iterdump()))


async def test_draft_saved_during_a_write_keeps_the_confirmed_receipt(publisher, instance, store, draft, catalog):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native

    async def create(ref, scene, panel, **kwargs):
        # Another tab saves a new draft revision while this write is in flight.
        revision = store.get_draft(instance, "group")["revision"]
        store.save_draft(instance, "group", draft, {}, revision, fingerprint="b" * 64)
        native.extension_status.return_value = ledger(
            kwargs["operation_id"], "create_panel", "succeeded", {"method": "POST", "path": "/v2/panels"},
            {"state": "succeeded", "panel_id": "0001"},
        )
        native.get_panel.return_value = detail_of(reserved["canonical"], "0001")
        return {"panel_id": "0001"}

    native.create_panel.side_effect = create
    summary = await publish(publisher, instance, reserved)
    assert summary["state"] == "synced" and summary["has_panel"] and summary["operation_id"] is None
    assert summary["revision"] == 1 and summary["can_reserve"] and not summary["can_publish"]
    state = store.scope(instance, "group")
    assert state["panel_id"] == "0001" and state["previous"] == reserved["canonical"]
    assert state["pending"] is None and state["state"] == "synced" and state["revision"] == 1
    assert store.get_draft(instance, "group")["revision"] == 2


@pytest.mark.parametrize("failed_read", ["extension_status", "get_panel"])
async def test_create_read_back_failure_keeps_the_operation_until_reconciled(publisher, instance, store, draft,
                                                                            catalog, failed_read):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native
    remote_create(native, reserved["canonical"])
    getattr(native, failed_read).side_effect = TimeoutError("slow")
    summary = await publish(publisher, instance, reserved)
    assert summary["state"] == "unknown" and summary["error"] == "unconfirmed"
    op_id = native.create_panel.await_args.kwargs["operation_id"]
    assert summary["operation_id"] == op_id and not summary["has_panel"]
    state = store.scope(instance, "group")
    assert state["pending"] == {"op_id": op_id, "kind": "create_panel"} and state["panel_id"] is None
    assert state["canonical"] == reserved["canonical"] and state["previous"] is None
    for action in ("publish", "reserve", "release"):
        with pytest.raises(RevisionConflict):
            await publish(publisher, instance, state, **{"confirm": action != "publish"})
    with pytest.raises(RevisionConflict):
        begin_operation(store, instance, "group", state)
    getattr(native, failed_read).side_effect = None
    native.get_panel.return_value = detail_of(reserved["canonical"], "0001")
    checked = await query(publisher, instance, state)
    assert checked["state"] == "synced" and checked["operation_id"] is None
    assert native.create_panel.await_count == 1 and native.update_panel.await_count == 0
    assert "slow" not in str(list(store.db.iterdump()))


@pytest.mark.parametrize("phase, outcome", [("result_unknown", "unknown"), ("partial", "partial")])
async def test_unconfirmed_create_results_keep_the_operation_id(publisher, instance, store, draft, catalog, phase,
                                                                outcome):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native

    async def create(ref, scene, panel, **kwargs):
        op_id = kwargs["operation_id"]
        native.extension_status.return_value = ledger(
            op_id, "create_panel", outcome, {"method": "POST", "path": "/v2/panels"}, error={"code": "qq_api_error"},
        )
        raise adapter_error("qq_api_error", phase, op_id)

    native.create_panel.side_effect = create
    summary = await publish(publisher, instance, reserved)
    assert summary["state"] == outcome and summary["operation_id"] == native.extension_status.await_args.args[1]
    state = store.scope(instance, "group")
    assert state["pending"] and state["panel_id"] is None
    for attempt in (lambda: publish(publisher, instance, state), lambda: query(publisher, instance, state, "reserve"),
                    lambda: query(publisher, instance, state, "release")):
        with pytest.raises(RevisionConflict):
            await attempt()
    with pytest.raises(RevisionConflict):
        begin_operation(store, instance, "group", state)
    assert native.create_panel.await_count == 1
    assert "fixture-private" not in str(list(store.db.iterdump()))


async def test_ledger_not_sent_respects_retry_time(publisher, instance, store, draft, catalog):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native

    async def create(ref, scene, panel, **kwargs):
        op_id = kwargs["operation_id"]
        native.extension_status.return_value = ledger(
            op_id, "create_panel", "not_sent", {"method": "POST", "path": "/v2/panels"},
            error={"code": "connect_failed", "retry_after": "60", "message": "private text"},
        )
        raise adapter_error("connect_failed", "not_sent", op_id)

    native.create_panel.side_effect = create
    now = time.time()
    summary = await publish(publisher, instance, reserved)
    assert summary["state"] == "failed" and summary["error"] == "not_sent"
    assert summary["retry_at"] >= now + 60 and summary["operation_id"] is None
    assert not summary["can_reserve"] and not summary["can_publish"] and not summary["can_release"]
    state = store.scope(instance, "group")
    assert state["pending"] is None and state["panel_id"] is None
    with pytest.raises(RevisionConflict):
        await query(publisher, instance, state, "reserve")
    assert "private text" not in str(list(store.db.iterdump()))
    native.get_panel.assert_not_awaited()


@pytest.mark.parametrize("code, phase, operation_id, settled", [
    ("panel_writes_disabled", "not_sent", None, True),
    ("panel_writes_disabled", "result_unknown", None, False),
    ("panel_writes_disabled", "not_sent", "op", False),
    (None, "not_sent", None, False),
])
async def test_only_a_pre_ledger_refusal_settles_without_a_receipt(publisher, instance, store, draft, catalog, code,
                                                                   phase, operation_id, settled):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native
    native.create_panel.side_effect = adapter_error(code, phase, operation_id)
    native.extension_status.side_effect = adapter_error("operation_not_found")
    summary = await publish(publisher, instance, reserved)
    state = store.scope(instance, "group")
    if settled:
        assert summary["state"] == "failed" and summary["error"] == "not_sent"
        assert summary["retry_at"] is None and summary["operation_id"] is None and summary["can_reserve"]
        assert state["pending"] is None and state["error"] == "not_sent"
        native.extension_status.side_effect = None
        again = await query(publisher, instance, state, "reserve")
        assert again["state"] == "reserved" and again["can_publish"]
        remote_create(native, store.scope(instance, "group")["canonical"])
        assert (await publish(publisher, instance, store.scope(instance, "group")))["state"] == "synced"
    else:
        assert summary["state"] == "unknown" and summary["operation_id"] == native.create_panel.await_args.kwargs["operation_id"]
        assert state["pending"] and state["error"] == "unconfirmed"
        native.get_panel.assert_not_awaited()
    assert native.create_panel.await_count == (2 if settled else 1)


async def test_rejected_create_allows_a_new_reservation(publisher, instance, store, draft, catalog):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native

    async def create(ref, scene, panel, **kwargs):
        op_id = kwargs["operation_id"]
        native.extension_status.return_value = ledger(
            op_id, "create_panel", "rejected", {"method": "POST", "path": "/v2/panels"}, error={"code": "panel_invalid"},
        )
        raise adapter_error("panel_invalid", "rejected", op_id)

    native.create_panel.side_effect = create
    summary = await publish(publisher, instance, reserved)
    assert summary["state"] == "failed" and summary["error"] == "rejected"
    assert summary["retry_at"] is None and summary["can_reserve"] and summary["can_release"]
    native.get_panel.assert_not_awaited()
    again = await query(publisher, instance, store.scope(instance, "group"), "reserve")
    assert again["state"] == "reserved" and again["can_publish"]
    remote_create(native, store.scope(instance, "group")["canonical"])
    assert (await publish(publisher, instance, store.scope(instance, "group")))["state"] == "synced"
    assert native.create_panel.await_count == 2


@pytest.fixture
async def synced(publisher, instance, store, draft, catalog):
    reserved = reserve(store, instance, draft, catalog)
    remote_create(publisher.native, reserved["canonical"])
    summary = await publish(publisher, instance, reserved)
    assert summary["state"] == "synced"
    return publisher, store.scope(instance, "group"), reserved["canonical"]


async def test_update_pauses_on_remote_drift_without_sending(synced, instance, store, draft, catalog):
    publisher, original, _ = synced
    native = publisher.native
    draft["intent"]["menu_only"] = True
    updated = reserve(store, instance, draft, catalog)
    native.get_panel.return_value["panel"]["remark"] = "manual override"
    summary = await publish(publisher, instance, updated, revision=2)
    assert summary["state"] == "panel_drift" and not summary["can_publish"]
    state = store.scope(instance, "group")
    assert state["resume_state"] == "reserved" and state["error"] is None and state["checked"]
    assert state["pending"] is None and state["previous"] == original["canonical"]
    native.update_panel.assert_not_awaited()
    native.get_panel.return_value["panel"]["remark"] = original["canonical"]["panel"]["remark"]
    restored = await query(publisher, instance, state, revision=2)
    assert restored["state"] == "reserved" and restored["can_publish"]
    assert store.scope(instance, "group")["error"] is None and restored["error"] is None
    remote_update(native, updated["canonical"])
    result = await publish(publisher, instance, store.scope(instance, "group"), revision=2)
    assert result["state"] == "synced" and result["has_panel"]
    op_id = native.update_panel.await_args.kwargs["operation_id"]
    native.update_panel.assert_awaited_once_with(
        {"platform_id": instance.platform_id, "generation": instance.generation, "owner_token": "fixture-private"},
        "0001", updated["canonical"]["panel"], operation_id=op_id,
    )
    assert store.scope(instance, "group")["previous"] == updated["canonical"]
    assert native.extension_status.await_args.args[1] == op_id


async def test_update_without_content_change_records_synced_without_sending(synced, instance, store, draft, catalog):
    publisher, original, _ = synced
    same = reserve(store, instance, draft, catalog)
    assert same["canonical"] == same["previous"] == original["canonical"]
    summary = await publish(publisher, instance, same, revision=2)
    assert summary["state"] == "synced" and summary["has_panel"] and summary["checked"]
    assert summary["error"] is None and summary["retry_at"] is None
    publisher.native.update_panel.assert_not_awaited()
    publisher.native.create_panel.assert_awaited_once()
    assert store.scope(instance, "group")["previous"] == original["canonical"]


async def test_update_verifies_the_new_version_before_reporting_synced(synced, instance, store, draft, catalog):
    publisher, _, _ = synced
    native = publisher.native
    draft["intent"]["menu_only"] = True
    updated = reserve(store, instance, draft, catalog)
    remote_update(native, updated["canonical"], version=3)
    report = native.update_panel.side_effect

    async def stale_detail(*args, **kwargs):
        result = await report(*args, **kwargs)
        native.get_panel.return_value = detail_of(updated["canonical"], "0001", 2)
        return result

    native.update_panel.side_effect = stale_detail
    drift = await publish(publisher, instance, updated, revision=2)
    assert drift["state"] == "panel_drift" and native.update_panel.await_count == 1
    assert store.scope(instance, "group")["pending"] == {"op_id": native.update_panel.await_args.kwargs["operation_id"], "kind": "update_panel"}
    native.get_panel.return_value = detail_of(updated["canonical"], "0001", 3)
    assert (await query(publisher, instance, store.scope(instance, "group"), revision=2))["state"] == "synced"
    assert native.update_panel.await_count == 1


async def test_robot_lock_serializes_publishes_and_cancellation_keeps_pending(publisher, store, instance, draft,
                                                                              catalog):
    reserved = reserve(store, instance, draft, catalog)
    native = publisher.native
    entered = asyncio.Event()

    async def hold(ref, scene, panel, **kwargs):
        native.extension_status.return_value = ledger(
            kwargs["operation_id"], "create_panel", "succeeded", {"method": "POST", "path": "/v2/panels"},
            {"state": "succeeded", "panel_id": "0001"},
        )
        native.get_panel.return_value = detail_of(reserved["canonical"], "0001")
        entered.set()
        await asyncio.Event().wait()

    native.create_panel.side_effect = hold
    task = asyncio.create_task(publish(publisher, instance, reserved))
    await asyncio.wait_for(entered.wait(), 1)
    pending = store.scope(instance, "group")
    assert pending["state"] == "unknown" and pending["pending"]["kind"] == "create_panel"
    assert pending["pending"]["op_id"] == native.create_panel.await_args.kwargs["operation_id"]
    with pytest.raises(RevisionConflict, match="正在核对"):
        await publisher.coordinate(instance, "dm", "publish", {"confirm_publish": True, "version": 0, "revision": 0})
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    after = store.scope(instance, "group")
    assert after == pending and not publisher._busy
    settled = await query(publisher, instance, after)
    assert settled["state"] == "synced" and native.create_panel.await_count == 1


async def test_deleted_panel_detach_requires_recheck_and_preserves_draft(synced, instance, store):
    publisher, state, _ = synced
    native = publisher.native
    missing = RuntimeError("missing")
    missing.business_code = 40030006
    original = native.get_panel.return_value
    drifted = deepcopy(original)
    drifted["panel"]["remark"] = "manual"
    native.get_panel.return_value = drifted
    drift = await query(publisher, instance, state)
    assert drift["state"] == "panel_drift" and drift["observation"] is None and not drift["can_detach"]
    with pytest.raises(RevisionConflict):
        await query(publisher, instance, store.scope(instance, "group"), "detach")
    native.get_panel.side_effect = missing
    missing_drift = await query(publisher, instance, drift)
    assert missing_drift["observation"] == "panel_missing" and missing_drift["can_detach"]
    native.get_panel.side_effect = None
    native.get_panel.return_value = original
    restored = await query(publisher, instance, missing_drift, "detach")
    assert restored["state"] == "synced" and restored["has_panel"] and not restored["can_detach"]
    assert store.scope(instance, "group")["panel_id"] == "0001"
    native.get_panel.side_effect = missing
    missing_drift = await query(publisher, instance, store.scope(instance, "group"))
    assert missing_drift["can_detach"]
    detached = await query(publisher, instance, missing_drift, "detach")
    assert detached["state"] == "free" and not detached["has_panel"] and not detached["can_detach"]
    assert store.scope(instance, "group") == {"version": missing_drift["version"] + 1, "owner": None}
    assert store.get_draft(instance, "group")["revision"] == 1


def test_retry_at_clamps_and_parses_naive_dates():
    assert _retry_at({"code": "connect_failed", "retry_after": "999999"}, 1000.0) == 4600.0
    assert _retry_at({"code": "connect_failed", "retry_after": "Thu, 01 Jan 1970 01:00:00"}, 0.0) == 3600.0
