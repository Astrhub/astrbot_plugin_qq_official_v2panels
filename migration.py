"""Validate the adapter's v1 export before importing any scene."""

import json
import math

from .catalog import (
    HASH,
    MENU_ID,
    SCENES,
    CatalogError,
    check_intent,
    check_selection,
    identifier,
    width,
)

MAX_SNAPSHOT = 1024 * 1024


class SnapshotRejected(ValueError):
    """The export cannot be used for a local migration."""


def _fields(value, names: str) -> None:
    if type(value) is not dict or set(value) != set(names.split()):
        raise SnapshotRejected("快照字段缺失或含有额外字段，请重新导出。")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise SnapshotRejected("快照中有重复字段。")
    return obj


def parse_snapshot(raw: str) -> dict:
    if type(raw) is not str or len(raw.encode()) > MAX_SNAPSHOT:
        raise SnapshotRejected("请选择不超过 1 MiB 的 JSON 快照。")
    return json.loads(raw, object_pairs_hook=_unique)


def _hash(value) -> bool:
    return type(value) is str and HASH.fullmatch(value) is not None


def _previous(scene: str, previous: dict, intent: dict) -> None:
    field = "group_openids" if scene == "group" else "user_openids"
    specific = intent["target_type"] == "specific"
    _fields(previous, "scope target_type panel" + (" " + field if specific else ""))
    if (
        previous["scope"] != scene
        or previous["target_type"] != intent["target_type"]
        or previous.get(field, []) != sorted(intent["targets"])
    ):
        raise SnapshotRejected("旧面板的场景或目标与托管记录不一致。")
    panel = previous["panel"]
    _fields(panel, "items remark")
    if (
        type(panel["remark"]) is not str
        or width(panel["remark"]) > 255
        or type(panel["items"]) is not list
        or len(panel["items"]) > 20
    ):
        raise SnapshotRejected("旧面板基线无效。")
    for item in panel["items"]:
        _fields(item, "type name desc only_admin")
        if (
            item["type"] != "command"
            or type(item["name"]) is not str
            or width(item["name"]) > 14
            or type(item["desc"]) is not str
            or width(item["desc"]) > 30
            or type(item["only_admin"]) is not bool
        ):
            raise SnapshotRejected("旧面板含无效指令。")


def _managed(row: dict, platform_id: str, scene: str) -> None:
    _fields(
        row,
        "state enabled platform_id panel_id intent previous has_pending pending_op_id "
        "has_manual manual_op_id fingerprint checked migratable blockers",
    )
    if (
        row["state"] not in ("not_managed", "paused", "failed", "blocked", "synced")
        or row["migratable"] is not True
        or row["blockers"] != []
        or row["enabled"] is not False
        or row["has_pending"] is not False
        or row["pending_op_id"] is not None
        or row["has_manual"] is not False
        or row["manual_op_id"] is not None
        or row["platform_id"] not in (None, platform_id)
    ):
        raise SnapshotRejected(f"{scene} 仍有托管、未决操作或归属冲突。")
    checked = row["checked"]
    if checked is not None and (
        type(checked) not in (float, int) or not math.isfinite(checked)
    ):
        raise SnapshotRejected("快照检查时间无效。")
    if row["fingerprint"] is not None and not _hash(row["fingerprint"]):
        raise SnapshotRejected("快照指纹无效。")
    if row["intent"] is not None:
        check_intent(scene, row["intent"])
    if row["panel_id"] is None and row["previous"] is None and row["state"] != "synced":
        return
    if (
        not identifier(row["panel_id"]) or row["panel_id"] in (".", "..")
        or row["platform_id"] != platform_id
        or row["intent"] is None
    ):
        raise SnapshotRejected("旧面板缺少有效的归属或目标。")
    _previous(scene, row["previous"], row["intent"])


def validate_snapshot(snapshot: dict, platform_id: str, identity: dict) -> None:
    _fields(
        snapshot,
        "schema_version platform_id identity remote_menu_sync migratable "
        "settings command_bindings managed_panels",
    )
    if type(snapshot["schema_version"]) is not int or snapshot["schema_version"] != 1:
        raise SnapshotRejected("仅支持版本 1 的迁移快照。")
    if snapshot["platform_id"] != platform_id or snapshot["identity"] != identity:
        raise SnapshotRejected("快照与当前实例、AppID 或环境不一致。")
    if type(snapshot["remote_menu_sync"]) is not bool or snapshot["migratable"] is not True:
        raise SnapshotRejected("请先在适配器中停用旧托管并核对未决操作。")
    settings = snapshot["settings"]
    _fields(settings, "revision applied_revision draft_panels applied_panels")
    revision, applied = settings["revision"], settings["applied_revision"]
    if type(revision) is not int or type(applied) is not int or not 0 <= applied <= revision:
        raise SnapshotRejected("快照版本号无效。")
    for group in (settings["draft_panels"], settings["applied_panels"], snapshot["managed_panels"]):
        _fields(group, " ".join(SCENES))
    selected = set()
    for scene in SCENES:
        try:
            check_selection(settings["draft_panels"][scene])
            selection = settings["applied_panels"][scene]
            check_selection(selection)
            if selection["mode"] == "custom":
                selected.update(selection["selected"])
            _managed(snapshot["managed_panels"][scene], platform_id, scene)
        except CatalogError as exc:
            raise SnapshotRejected(str(exc)) from exc
    bindings = snapshot["command_bindings"]
    if type(bindings) is not dict or any(
        key not in selected or key == MENU_ID or not _hash(value)
        for key, value in bindings.items()
    ):
        raise SnapshotRejected("旧命令绑定与已应用的选择不符。")
