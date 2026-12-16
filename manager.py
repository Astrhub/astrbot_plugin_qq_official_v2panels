"""Read live QQ service data, coordinate local editing and publish reserved panels."""

import asyncio
import time
from collections import Counter

from astrbot.api.platform import MessageSession, MessageType

from .catalog import (
    SCENES,
    CatalogError,
    build_plan,
    check_draft,
    digest,
    project_catalog,
)
from .reconciliation import (
    BLOCKER_MESSAGES,
    PANEL_LIMIT,
    _detail,
    _matches,
    begin_operation,
    canonical,
    reconcile,
    reservable,
    reservation,
    robot_panel_count,
    settle_write,
    validate_panel_status,
)
from .store import Instance, PanelStore, PanelStoreError, PanelWriteDisabled, RevisionConflict

PLATFORMS = ("qq_official_v2", "qq_official_v2_webhook")
STATUS_UNAVAILABLE = {"service_stopped", "extension_storage_unavailable"}


class PanelManager:
    def __init__(self, store: PanelStore, context, native, extension, token: str):
        self.store = store
        self.context = context
        self.native = native
        self.extension = extension
        self._token = token
        self._busy: set[str] = set()

    def revoke(self) -> None:
        self._token = None

    def _check(self) -> None:
        if not self._token or self.store.closed:
            raise PanelStoreError("适配器服务已断开，请刷新。")

    async def instances(self) -> list[Instance]:
        self._check()
        refs = await self.native.list_instances()
        self._check()
        configs = self.context.get_config().get("platform", [])
        counts = Counter(ref["platform_id"] for ref in refs)
        result = []
        for ref in refs:
            name = ref["platform_id"]
            matching = [cfg for cfg in configs if cfg.get("id") == name]
            if counts[name] != 1 or len(matching) != 1:
                raise PanelStoreError("平台实例 ID 不唯一。")
            cfg = matching[0]
            if cfg.get("type") not in PLATFORMS or cfg.get("enable") is not True:
                continue
            environment = ref.get("environment") or "production"
            result.append(Instance(name, cfg.get("appid"), environment, ref["generation"]))
        return result

    @staticmethod
    def stamp(instance: Instance) -> str:
        return digest([instance.key, instance.generation])

    async def resolve(self, platform_id: str, stamp: str) -> Instance:
        for instance in await self.instances():
            if instance.platform_id == platform_id and self.stamp(instance) == stamp:
                return instance
        raise RevisionConflict("实例已变更或已停用，请刷新后重新选择。")

    def _ref(self, instance: Instance) -> dict:
        self._check()
        return {
            "platform_id": instance.platform_id,
            "generation": instance.generation,
            "owner_token": self._token,
        }

    async def _panel_status(self, instance: Instance, scene: str, *, strict: bool = False):
        """Read the adapter's live gate state; only a lenient read may report it as unavailable."""
        ref = self._ref(instance)
        if self.extension is None or not hasattr(self.extension, "panel_status"):
            return self._status_unavailable(strict)
        try:
            raw = await self.extension.panel_status(ref, scene)
        except (AttributeError, NotImplementedError):
            return self._status_unavailable(strict)
        except Exception as exc:
            if not strict and getattr(exc, "code", None) in STATUS_UNAVAILABLE:
                return None
            raise
        return validate_panel_status(raw, scene)

    @staticmethod
    def _status_unavailable(strict: bool):
        if strict:
            raise PanelStoreError("适配器不支持实时旧托管状态核验，已暂停发布。")
        return None

    def _publish_blockers(self, instance: Instance, scene: str, coord) -> list[str]:
        blockers = set()
        if coord is None:
            blockers.add("legacy_status_unavailable")
        else:
            if not coord["panel_writes"]:
                blockers.add("panel_writes_disabled")
            if coord["remote_menu_sync"]:
                blockers.add("remote_menu_sync_enabled")
            if not coord["robot_legacy_migratable"]:
                blockers.update(coord["robot_legacy_blockers"] or ["legacy_unmigratable"])
            if coord["legacy"]["has_panel"]:
                blockers.add("legacy_panel_present")
        if self.store.has_active_legacy_snapshot(instance, scene):
            blockers.add("imported_legacy_panel_present")
        return sorted(blockers)

    async def _gate(self, instance: Instance, scene: str) -> dict:
        coord = await self._panel_status(instance, scene, strict=True)
        blockers = self._publish_blockers(instance, scene, coord)
        if "panel_writes_disabled" in blockers:
            raise PanelWriteDisabled("适配器未启用面板写入，请先在适配器中开启 panel_writes 并应用。")
        if blockers:
            raise RevisionConflict("发布前检查未通过：" + "".join(
                BLOCKER_MESSAGES.get(code, "适配器报告了阻断原因：" + code + "。") for code in blockers
            ))
        return coord

    async def _catalogs(self, instance: Instance, scene: str, targets: list[str]) -> list[dict]:
        ref = self._ref(instance)
        if targets:
            result = await self.extension.observed_targets(ref, scene, targets)
            if result.get("missing") != [] or result.get("observed") != targets:
                raise CatalogError("目标没有当前机器人的有效聊天记录，请核对 OpenID。")
            kind = MessageType.GROUP_MESSAGE if scene == "group" else MessageType.FRIEND_MESSAGE
            semaphore = asyncio.Semaphore(4)

            async def fetch(target):
                async with semaphore:
                    self._check()
                    origin = str(MessageSession(instance.platform_id, kind, target))
                    return await self.extension.command_catalog(
                        ref, scene, {"unified_msg_origin": origin}
                    )

            raw = list(await asyncio.gather(*(fetch(target) for target in targets)))
        else:
            routed = await self.extension.routed_catalogs(ref, scene)
            if (
                routed.get("scene") != scene
                or type(routed.get("variants")) is not list
                or not routed["variants"]
                or routed.get("primary") != routed["variants"][0]
            ):
                raise CatalogError("路由目录不完整。")
            raw = routed["variants"]
        self._check()
        catalogs = {}
        for item in raw:
            catalog = project_catalog(item, scene)
            version = catalog["version"]
            if version in catalogs and catalogs[version] != catalog:
                raise CatalogError("适配器返回了版本相同但内容不同的目录。")
            catalogs[version] = catalog
        return list(catalogs.values())

    async def _view(self, instance: Instance, scene: str, revision: int, state: dict) -> dict:
        return self._summary(instance, scene, revision, state, await self._panel_status(instance, scene))

    async def load(self, instance: Instance, scene: str) -> dict:
        if scene not in SCENES:
            raise CatalogError("场景无效。")
        catalogs = await self._catalogs(instance, scene, [])
        await self.resolve(instance.platform_id, self.stamp(instance))
        draft = self.store.get_draft(instance, scene)
        options = self.store.catalog_options(instance, scene, catalogs)
        return {
            "catalog": options,
            "draft": draft["body"],
            "revision": draft["revision"],
            "confirmed": list(draft["bindings"]),
            "scope": await self._view(instance, scene, draft["revision"], self.store.scope(instance, scene)),
        }

    async def preview(self, instance: Instance, scene: str, body: dict, *, save=False) -> dict:
        draft = body.get("draft")
        check_draft(scene, draft)
        targets = draft["intent"]["targets"]
        catalogs = await self._catalogs(instance, scene, targets)
        plan = build_plan(catalogs, draft)
        await self.resolve(instance.platform_id, self.stamp(instance))
        current = self.store.get_draft(instance, scene)
        revision = body.get("revision")
        if type(revision) is not int or current["revision"] != revision:
            raise RevisionConflict("草稿已变更，请刷新后再编辑。")
        stamp = digest([self.stamp(instance), scene, revision, draft, plan])
        if save:
            if body.get("confirm") is not True or body.get("preview_id") != stamp:
                raise RevisionConflict("请重新预览并确认当前指令来源。")
            revision = self.store.save_draft(
                instance, scene, draft, plan["bindings"], revision, fingerprint=digest(plan)
            )
        return {
            "items": plan["items"],
            "preview_id": stamp,
            "revision": revision,
            "scope": await self._view(instance, scene, revision, self.store.scope(instance, scene)),
            "changed": [
                key for key, value in plan["bindings"].items()
                if current["bindings"].get(key) != value
            ],
        }

    def _summary(self, instance: Instance, scene: str, revision: int, state: dict, coord=None) -> dict:
        if state["owner"] not in (None, instance.platform_id):
            return {"state": "foreign_owner", "version": state["version"]}
        confirmed = self.store.confirmed_plan(instance, scene, revision)
        editable = reservable(state)
        blockers = self._publish_blockers(instance, scene, coord)
        return {
            "state": state.get("state", "free"), "version": state["version"],
            "revision": state.get("revision"), "error": state.get("error"),
            "operation_id": (state.get("pending") or {}).get("op_id"),
            "checked": state.get("checked"), "retry_at": state.get("retry_at"),
            "observation": state.get("observation"), "count": state.get("count"),
            "fingerprint": state.get("fingerprint"), "has_panel": bool(state.get("panel_id")),
            "panel_writes": bool(coord and coord["panel_writes"]),
            "publish_blockers": blockers,
            "can_publish": (
                state["owner"] == instance.platform_id and state.get("state") == "reserved" and editable
                and state.get("revision") == revision and bool(confirmed)
                and confirmed == state.get("fingerprint") and not blockers
            ),
            "can_reserve": editable and bool(confirmed) and (
                revision != state.get("revision") or state.get("state") == "failed"
            ),
            "can_release": editable and state["owner"] is not None and not state.get("panel_id"),
            "can_detach": (
                state["owner"] == instance.platform_id and not state.get("pending")
                and bool(state.get("panel_id")) and state.get("state") == "panel_drift"
                and state.get("observation") == "panel_missing"
            ),
            "can_dismiss_legacy": bool(
                coord is not None and not coord["legacy"]["has_panel"]
                and self.store.has_active_legacy_snapshot(instance, scene)
            ),
        }

    async def coordinate(self, instance: Instance, scene: str, action: str, body: dict) -> dict:
        self._check()
        if scene not in SCENES:
            raise CatalogError("场景无效。")
        if action == "publish":
            if body.get("confirm_publish") is not True:
                raise CatalogError("请先勾选发布确认。")
        elif action != "reconcile" and body.get("confirm") is not True:
            raise CatalogError("请确认本地预留操作。")
        if instance.robot in self._busy:
            raise RevisionConflict("该机器人正在核对面板，请稍后刷新。")
        self._busy.add(instance.robot)
        try:
            return await self._transition(instance, scene, action, body)
        finally:
            self._busy.remove(instance.robot)

    async def _transition(self, instance: Instance, scene: str, action: str, body: dict) -> dict:
        state = self.store.scope(instance, scene)
        draft = self.store.get_draft(instance, scene)
        revision = draft["revision"]
        if (
            type(body.get("version")) is not int or body["version"] != state["version"]
            or type(body.get("revision")) is not int or body["revision"] != revision
            or state["owner"] not in (None, instance.platform_id)
        ):
            raise RevisionConflict("草稿或预留已变更，或其他实例已预留该场景。")
        if action == "publish":
            return await self._publish(instance, scene, body, state, draft, revision)
        if action == "detach":
            return await self._detach(instance, scene, state, revision)
        if action == "dismiss_legacy":
            return await self._dismiss_legacy(instance, scene, state, revision)
        summary = self._summary(instance, scene, revision, state, await self._panel_status(instance, scene))
        if action == "reserve" and summary["can_reserve"]:
            catalogs = await self._catalogs(instance, scene, draft["body"]["intent"]["targets"])
            plan = build_plan(catalogs, draft["body"])
            if digest(plan) != self.store.confirmed_plan(instance, scene, revision):
                raise RevisionConflict("目录已变更，请重新预览并保存草稿。")
            changes = reservation(scene, draft, plan, state)
        elif action == "release" and summary["can_release"]:
            changes = None
        elif action == "reconcile":
            imported = None
            if self.store.has_active_legacy_snapshot(instance, scene):
                snapshot = self.store.imported_snapshot(instance)
                imported = snapshot["managed_panels"][scene]
            changes = await reconcile(self.native, self._ref(instance), scene, state, imported)
            changes["checked"] = time.time()
        else:
            raise RevisionConflict("请先确认草稿，并核对当前场景的预留和未决操作。")
        await self.resolve(instance.platform_id, self.stamp(instance))
        if action == "reconcile" and state["owner"] is None:
            if self.store.scope(instance, scene) != state or self.store.get_draft(instance, scene) != draft:
                raise RevisionConflict("核对期间工作区已变更，请刷新。")
            return await self._view(instance, scene, revision, state) | changes
        saved = self.store.save_scope(instance, scene, state, changes, draft_revision=revision)
        return await self._view(instance, scene, revision, saved)

    async def _detach(self, instance: Instance, scene: str, state: dict, revision: int) -> dict:
        summary = self._summary(instance, scene, revision, state)
        if not summary["can_detach"]:
            raise RevisionConflict("只有远端已删除且没有未决操作的已预留面板才能解绑。")
        ref = self._ref(instance)
        detail = await _detail(self.native, ref, state["panel_id"])
        if detail is None:
            await self.resolve(instance.platform_id, self.stamp(instance))
            saved = self.store.save_scope(instance, scene, state, None, draft_revision=revision)
            return await self._view(instance, scene, revision, saved)
        changes = {
            "observation": None,
            "checked": time.time(),
        }
        if _matches(detail, state["panel_id"], state["previous"]):
            changes.update(state=state.get("resume_state") or state["state"], resume_state=None)
        else:
            changes.update(
                state="panel_drift",
                resume_state=state.get("resume_state") or state["state"],
            )
        await self.resolve(instance.platform_id, self.stamp(instance))
        saved = self.store.save_scope(instance, scene, state, changes, draft_revision=revision)
        return await self._view(instance, scene, revision, saved)

    async def _dismiss_legacy(self, instance: Instance, scene: str, state: dict, revision: int) -> dict:
        if not self.store.has_active_legacy_snapshot(instance, scene):
            raise RevisionConflict("没有需要解除的本地旧快照阻断。")
        coord = await self._panel_status(instance, scene, strict=True)
        if coord["legacy"]["has_panel"]:
            raise RevisionConflict("适配器的旧托管仍记录着此场景的面板，请先在适配器中停用旧托管并核对。")
        await self.resolve(instance.platform_id, self.stamp(instance))
        self.store.dismiss_legacy_snapshot(instance, scene)
        return self._summary(instance, scene, revision, state, coord)

    async def _record(self, instance: Instance, scene: str, before: dict, changes: dict, revision: int) -> dict:
        """Save a remote check result without sending anything to QQ."""
        await self.resolve(instance.platform_id, self.stamp(instance))
        saved = self.store.save_scope(instance, scene, before, changes, draft_revision=revision)
        return await self._view(instance, scene, revision, saved)

    async def _publish(self, instance: Instance, scene: str, body: dict, state: dict, draft: dict,
                       revision: int) -> dict:
        fingerprint = state.get("fingerprint")
        if (
            state.get("state") != "reserved" or not reservable(state)
            or state.get("revision") != revision
            or type(body.get("fingerprint")) is not str or body["fingerprint"] != fingerprint
            or not fingerprint or self.store.confirmed_plan(instance, scene, revision) != fingerprint
        ):
            raise RevisionConflict("请先预留当前草稿，再确认发布。")
        ref = self._ref(instance)
        target = state["canonical"]
        await self._gate(instance, scene)
        catalogs = await self._catalogs(instance, scene, draft["body"]["intent"]["targets"])
        plan = build_plan(catalogs, draft["body"])
        desired = canonical(scene, draft["body"]["intent"], plan["items"], target["panel"]["remark"])
        if digest(plan) != fingerprint or desired != target:
            raise RevisionConflict("目录、目标或指令来源已变更，请重新预览、保存并预留。")
        if state["panel_id"] is None:
            if await robot_panel_count(self.native, ref) >= PANEL_LIMIT:
                raise RevisionConflict(f"该机器人四个场景的远端面板总数已达 {PANEL_LIMIT} 个上限，未自动删除旧面板。")
        else:
            previous = state.get("previous")
            if type(previous) is not dict or (previous | {"panel": target["panel"]}) != target:
                raise RevisionConflict("已有面板不能更换场景或目标。")
            detail = await _detail(self.native, ref, state["panel_id"])
            if not _matches(detail, state["panel_id"], previous):
                return await self._record(instance, scene, state, {
                    "state": "panel_drift", "resume_state": state.get("resume_state") or state["state"],
                    "observation": "panel_missing" if detail is None else None,
                    "checked": time.time(),
                }, revision)
            if target == previous:
                return await self._record(instance, scene, state, {
                    "state": "synced", "error": None, "retry_at": None, "observation": None, "checked": time.time(),
                }, revision)
        await self.resolve(instance.platform_id, self.stamp(instance))
        await self._gate(instance, scene)
        pending_state = begin_operation(self.store, instance, scene, state)
        op_id = pending_state["pending"]["op_id"]
        try:
            if pending_state["panel_id"] is None:
                targets = {field: target[field] for field in ("group_openids", "user_openids") if field in target}
                await self.native.create_panel(
                    ref, scene, target["panel"], target_type=target["target_type"], operation_id=op_id, **targets
                )
            else:
                await self.native.update_panel(ref, pending_state["panel_id"], target["panel"], operation_id=op_id)
        except asyncio.CancelledError:
            raise
        except Exception as write_error:
            changes = await settle_write(self.native, ref, pending_state, write_error)
        else:
            changes = await settle_write(self.native, ref, pending_state, None)
        # The write already left; a draft saved meanwhile must not discard its confirmed receipt.
        changes["checked"] = time.time()
        saved = self.store.save_scope(instance, scene, pending_state, changes)
        return await self._view(instance, scene, self.store.get_draft(instance, scene)["revision"], saved)
