"""Read live QQ service data and coordinate local editing."""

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
from .store import Instance, PanelStore, PanelStoreError, RevisionConflict

PLATFORMS = ("qq_official_v2", "qq_official_v2_webhook")


class PanelManager:
    def __init__(self, store: PanelStore, context, native, extension, token: str):
        self.store = store
        self.context = context
        self.native = native
        self.extension = extension
        self._token = token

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
            # The v1 adapter always normalizes legacy sandbox settings to production.
            result.append(Instance(name, cfg.get("appid"), "production", ref["generation"]))
        return result

    @staticmethod
    def stamp(instance: Instance) -> str:
        return digest([instance.key, instance.generation])

    async def resolve(self, platform_id: str, stamp: str) -> Instance:
        for instance in await self.instances():
            if instance.platform_id == platform_id and self.stamp(instance) == stamp:
                return instance
        raise RevisionConflict("实例已变更或已停用，请刷新后重新选择。")

    async def _catalogs(self, instance: Instance, scene: str, targets: list[str]) -> list[dict]:
        self._check()
        ref = {
            "platform_id": instance.platform_id,
            "generation": instance.generation,
            "owner_token": self._token,
        }
        if targets:
            result = await self.extension.observed_targets(ref, scene, targets)
            if result.get("missing") != [] or result.get("observed") != targets:
                raise CatalogError("目标没有当前机器人的有效聊天记录，请核对 OpenID。")
            kind = MessageType.GROUP_MESSAGE if scene == "group" else MessageType.FRIEND_MESSAGE
            raw = []
            for target in targets:
                self._check()
                origin = str(MessageSession(instance.platform_id, kind, target))
                raw.append(await self.extension.command_catalog(
                    ref, scene, {"unified_msg_origin": origin}
                ))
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
            catalogs[catalog["version"]] = catalog
        return list(catalogs.values())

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
            revision = self.store.save_draft(instance, scene, draft, plan["bindings"], revision)
        return {
            "items": plan["items"],
            "preview_id": stamp,
            "revision": revision,
            "changed": [
                key for key, value in plan["bindings"].items()
                if current["bindings"].get(key) != value
            ],
        }
