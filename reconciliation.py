"""Reconcile local panel reservations with adapter gates, QQ receipts and read-only views."""

import asyncio
import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from uuid import uuid4

from .catalog import MAX_ITEMS, SCENES, check_ids, digest, identifier
from .store import PanelStoreError, RevisionConflict

PANEL_LIMIT = 20
INVENTORY_LIMIT = 200
STATUS_FIELDS = {"scene": str, "panel_writes": bool, "remote_menu_sync": bool}
LEGACY_FIELDS = {
    "state": str, "enabled": bool, "foreign_owner": bool, "has_panel": bool,
    "has_pending": bool, "has_manual": bool, "migratable": bool,
}
BLOCKER_MESSAGES = {
    "panel_writes_disabled": "适配器未启用面板写入。",
    "remote_menu_sync_enabled": "适配器已启用远端菜单同步。",
    "legacy_panel_present": "适配器旧托管仍记录着此场景的面板。",
    "imported_legacy_panel_present": "已导入的旧快照仍记录着此场景的面板。",
    "legacy_scope_enabled": "适配器旧托管仍启用着某个场景。",
    "unresolved_state": "适配器旧托管有状态未决的面板。",
    "pending_write": "适配器旧托管有未完成的写入。",
    "unconfirmed_manual_override": "适配器旧托管有未确认的手动覆盖。",
    "foreign_owner": "适配器旧托管的面板属于其他实例。",
    "unresolved_legacy_op": "适配器账本中有未完成的旧面板同步。",
    "legacy_status_unavailable": "适配器暂不能提供旧托管状态。",
    "legacy_unmigratable": "适配器旧托管状态尚不可迁移。",
}


def _codes(value) -> bool:
    return type(value) is list and all(type(item) is str and 0 < len(item) <= 64 for item in value)


def validate_panel_status(raw, scene: str) -> dict:
    """Accept only the complete public status document for exactly this scene."""
    if (
        type(raw) is not dict
        or set(raw) != STATUS_FIELDS.keys() | {"legacy", "robot_legacy_migratable", "robot_legacy_blockers"}
        or raw["scene"] != scene
        or any(type(raw[field]) is not kind for field, kind in STATUS_FIELDS.items())
        or type(raw["robot_legacy_migratable"]) is not bool
        or not _codes(raw["robot_legacy_blockers"])
    ):
        raise PanelStoreError("适配器返回的旧托管状态不完整或场景不一致。")
    legacy = raw["legacy"]
    if (
        type(legacy) is not dict or set(legacy) != LEGACY_FIELDS.keys() | {"blockers"}
        or not legacy["state"] or not _codes(legacy["blockers"])
        or any(type(legacy[field]) is not kind for field, kind in LEGACY_FIELDS.items())
    ):
        raise PanelStoreError("适配器返回的旧托管状态不完整。")
    return raw


def canonical(scene: str, intent: dict, items: list, remark: str) -> dict:
    panel = {
        "items": [
            {"type": "command", "name": item["name"], "desc": item["desc"], "only_admin": False}
            for item in items
        ],
        "remark": remark,
    }
    result = {"scope": scene, "target_type": intent["target_type"], "panel": panel}
    if intent["targets"]:
        field = "group_openids" if scene == "group" else "user_openids"
        result[field] = sorted(intent["targets"])
    return result


def reservable(state: dict) -> bool:
    return (
        not state.get("pending") and state.get("state") not in ("unknown", "partial", "panel_drift")
        and (state.get("retry_at") or 0) <= time.time()
    )


def reservation(scene: str, draft: dict, plan: dict, state: dict) -> dict:
    if not reservable(state):
        raise RevisionConflict("请先核对未决操作或面板差异。")
    previous = state.get("previous")
    remark = previous["panel"]["remark"] if previous else "astrbot-v2:" + uuid4().hex
    desired = canonical(scene, draft["body"]["intent"], plan["items"], remark)
    if previous and (previous | {"panel": desired["panel"]}) != desired:
        raise RevisionConflict("已有面板不能更换场景或目标。")
    return {
        "state": "reserved", "revision": draft["revision"], "fingerprint": digest(plan),
        "canonical": desired, "previous": previous, "panel_id": state.get("panel_id"),
        "pending": None, "checked": None, "error": None, "retry_at": None,
        "observation": None, "count": None,
    }


def begin_operation(store, instance, scene: str, state: dict) -> dict:
    """Record an unresolved attempt before an operation ID can leave the workspace."""
    if (
        state["owner"] != instance.platform_id or state["state"] != "reserved"
        or state["pending"] or (state["retry_at"] or 0) > time.time()
        or store.confirmed_plan(instance, scene, state["revision"]) != state["fingerprint"]
    ):
        raise RevisionConflict("当前预留不允许登记新操作。")
    if store.has_active_legacy_snapshot(instance, scene):
        raise RevisionConflict("旧快照仍记录着此场景的面板，不能直接登记操作。")
    pending = {"op_id": uuid4().hex, "kind": "update_panel" if state["panel_id"] else "create_panel"}
    return store.save_scope(instance, scene, state, {
        "state": "unknown", "pending": pending, "checked": None, "retry_at": None,
        "observation": None, "count": None,
    }, draft_revision=state["revision"])


def _panel_id(value) -> bool:
    return identifier(value) and value not in (".", "..")


def _matches(detail, panel_id, expected, version=None) -> bool:
    if type(detail) is not dict or detail.get("panel_id") != panel_id:
        return False
    if detail.get("scope") != expected["scope"] or detail.get("target_type") != expected["target_type"]:
        return False
    if version is not None and (type(detail.get("version")) is not int or detail["version"] != version):
        return False
    for field in ("user_openids", "group_openids"):
        ids = detail.get(field)
        if ids is None and not expected.get(field):
            ids = []
        if not check_ids(ids, 1000) or sorted(ids) != expected.get(field, []):
            return False
    panel = detail.get("panel")
    if type(panel) is not dict or panel.keys() - {"items", "remark", "version"}:
        return False
    if panel.get("remark", "") != expected["panel"]["remark"]:
        return False
    items = panel.get("items")
    if type(items) is not list or len(items) > MAX_ITEMS:
        return False
    normalized = []
    for item in items:
        if type(item) is not dict or type(item.get("only_admin", False)) is not bool:
            return False
        normalized.append({"type": "command", "desc": "", "only_admin": False, **item})
    return normalized == expected["panel"]["items"]


async def _list_scene_ids(native, ref, scene) -> set[str]:
    """List one scene for information only; matching content cannot establish ownership."""
    cursor = None
    seen, ids = set(), set()
    for _ in range(8):
        page = await native.get_panels(ref, scene, cursor=cursor, limit=50)
        if type(page) is not dict or type(page.get("records")) is not list or type(page.get("is_end")) is not bool:
            raise PanelStoreError("面板列表不完整。")
        for record in page["records"]:
            if type(record) is not dict or record.get("scope") != scene or not _panel_id(record.get("panel_id")):
                raise PanelStoreError("面板列表中的场景或 ID 无效。")
            if record["panel_id"] in ids:
                raise PanelStoreError("面板列表中有重复 ID。")
            ids.add(record["panel_id"])
        cursor = page.get("next_cursor")
        if page["is_end"]:
            if cursor not in (None, ""):
                raise PanelStoreError("面板分页的结束标记与游标冲突。")
            return ids
        if type(cursor) is not str or not 0 < len(cursor) <= 4096 or cursor in seen:
            raise PanelStoreError("面板列表游标无效。")
        seen.add(cursor)
    raise PanelStoreError("面板列表分页超过上限。")


async def _scene_count(native, ref, scene) -> int:
    return len(await _list_scene_ids(native, ref, scene))


async def robot_panel_count(native, ref) -> int:
    """Count every remote panel of this robot across all four scenes."""
    semaphore = asyncio.Semaphore(4)

    async def list_scene(scene):
        async with semaphore:
            return await _list_scene_ids(native, ref, scene)

    ids = set()
    for found in await asyncio.gather(*(list_scene(scene) for scene in SCENES)):
        if ids & found:
            raise PanelStoreError("面板列表中有重复 ID。")
        ids |= found
        if len(ids) > INVENTORY_LIMIT:
            raise PanelStoreError("面板列表超过安全上限。")
    return len(ids)


def _retry_at(error, now):
    if type(error) is not dict:
        return None
    value = error.get("retry_after")
    if value is None and error.get("code") not in (
        "connect_failed", "network_failure", "request_deadline", "request_capacity",
        "extension_capacity", "qq_rate_limited",
    ):
        return None
    try:
        delay = float(value)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            delay = parsed.timestamp() - now
        except (ValueError, TypeError, AttributeError, OverflowError):
            delay = 5
    if not math.isfinite(delay):
        delay = 60
    return now + min(3600, max(5, delay))


async def _detail(native, ref, panel_id):
    try:
        return await native.get_panel(ref, panel_id)
    except Exception as exc:
        if getattr(exc, "business_code", None) == 40030006:
            return None
        raise


def _refused_before_ledger(write_error) -> bool:
    """A missing ledger row proves a rejection only when the adapter never accepted the operation ID."""
    return (
        getattr(write_error, "phase", None) == "not_sent"
        and getattr(write_error, "operation_id", None) is None
        and type(getattr(write_error, "code", None)) is str and bool(write_error.code)
    )


async def _receipt(native, ref, state, write_error=None) -> dict:
    pending = state["pending"]
    unresolved = {"state": "unknown", "error": "unconfirmed"}
    try:
        report = await native.extension_status(ref, pending["op_id"])
    except Exception as exc:
        if getattr(exc, "code", None) != "operation_not_found":
            raise
        if write_error is not None and _refused_before_ledger(write_error):
            error = {"code": write_error.code, "retry_after": getattr(write_error, "retry_after", None)}
            return {"state": "failed", "pending": None, "error": "not_sent", "retry_at": _retry_at(error, time.time())}
        return unresolved
    panel_id = state["panel_id"]
    context = {"method": "POST", "path": "/v2/panels"}
    if panel_id is not None:
        context = {"method": "PUT", "path": "/v2/panels/" + quote(panel_id, safe="")}
    if (
        type(report) is not dict or report.get("op_id") != pending["op_id"]
        or report.get("kind") != pending["kind"] or report.get("context") != context
    ):
        return unresolved
    outcome = report.get("state")
    if outcome == "partial":
        return {"state": "partial", "error": "partial"}
    if outcome in ("not_sent", "rejected") and report.get("result") is None:
        retry_at = _retry_at(report.get("error"), time.time()) if outcome == "not_sent" else None
        return {"state": "failed", "pending": None, "error": outcome, "retry_at": retry_at}
    result = report.get("result")
    if (
        outcome != "succeeded" or report.get("error") is not None
        or type(result) is not dict or result.get("state") != "succeeded"
    ):
        return unresolved
    version = None
    if panel_id is None:
        panel_id = result.get("panel_id")
        if not _panel_id(panel_id):
            return unresolved
    else:
        version = result.get("version")
        if type(version) is not int:
            return unresolved
    detail = await _detail(native, ref, panel_id)
    if not _matches(detail, panel_id, state["canonical"], version):
        return {
            "state": "panel_drift", "error": "panel_drift",
            "observation": "panel_missing" if detail is None else None,
        }
    return {
        "state": "synced", "panel_id": panel_id, "previous": state["canonical"],
        "pending": None, "error": None, "retry_at": None,
    }


async def settle_write(native, ref, state, write_error) -> dict:
    """Settle a sent write through the adapter ledger; a failed read-back keeps the operation pending."""
    try:
        return await _receipt(native, ref, state, write_error)
    except Exception:
        return {"state": "unknown", "error": "unconfirmed"}


async def reconcile(native, ref, scene: str, state: dict, imported: dict | None) -> dict:
    if state.get("state") == "partial":
        raise RevisionConflict("操作只完成了一部分，请保留记录并人工核对。")
    if state.get("pending"):
        return await _receipt(native, ref, state)
    if state.get("panel_id"):
        panel_id = state["panel_id"]
        detail = await _detail(native, ref, panel_id)
        if not _matches(detail, panel_id, state["previous"]):
            return {
                "state": "panel_drift",
                "resume_state": state.get("resume_state") or state["state"],
                "observation": "panel_missing" if detail is None else None,
            }
        if state["state"] == "panel_drift":
            return {"state": state["resume_state"], "resume_state": None, "observation": None}
        return {"state": state["state"], "observation": None}
    if imported and imported["panel_id"]:
        panel_id = imported["panel_id"]
        if not _panel_id(panel_id):
            raise PanelStoreError("快照中的面板 ID 无效。")
        detail = await _detail(native, ref, panel_id)
        matches = _matches(detail, panel_id, imported["previous"])
        return {"observation": "snapshot_match" if matches else "snapshot_drift"}
    return {"observation": "inventory", "count": await _scene_count(native, ref, scene)}
