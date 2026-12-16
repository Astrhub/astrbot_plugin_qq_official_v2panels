"""Project public AstrBot catalogs into a local QQ command panel."""

import hashlib
import json
import re

SCENES = ("group", "c2c", "channel", "dm")
MENU_ID = "qq-v2-panel-menu"
MAX_ITEMS = 20
MAX_TARGETS = 20
HASH = re.compile("[0-9a-f]{64}")


class CatalogError(ValueError):
    """The selection or a provider catalog is invalid."""


def digest(value) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def identifier(value) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= 512
        and value.strip() == value
        and all(ord(c) >= 32 for c in value)
    )


def check_ids(values, limit: int) -> bool:
    return (
        type(values) is list
        and len(values) <= limit
        and all(identifier(item) for item in values)
        and len(set(values)) == len(values)
    )


def check_selection(selection: dict) -> None:
    if (
        type(selection) is not dict
        or set(selection) != {"mode", "selected"}
        or selection["mode"] not in ("custom", "default")
        or not check_ids(selection["selected"], 500)
    ):
        raise CatalogError("指令选择格式无效。")


def check_intent(scene: str, intent: dict) -> None:
    if (
        scene not in SCENES
        or type(intent) is not dict
        or set(intent) != {"target_type", "targets", "menu_only"}
        or type(intent["menu_only"]) is not bool
        or intent["target_type"] not in ("all", "specific")
        or not check_ids(intent["targets"], MAX_TARGETS)
    ):
        raise CatalogError("请选择有效场景，目标最多为 20 个不同的 OpenID。")
    specific = intent["target_type"] == "specific"
    if specific != bool(intent["targets"]) or specific and scene not in ("group", "c2c"):
        raise CatalogError("仅群聊和单聊可以指定目标，且必须提供 OpenID。")


def check_draft(scene: str, draft: dict) -> None:
    if type(draft) is not dict or set(draft) != {"selection", "intent"}:
        raise CatalogError("草稿格式无效。")
    check_selection(draft["selection"])
    check_intent(scene, draft["intent"])


def default_intent() -> dict:
    return {"target_type": "all", "targets": [], "menu_only": False}


def width(text: str) -> int:
    return sum(1 if char.isascii() else 2 for char in text)


def short_description(text: str) -> str:
    line = text.partition("\n")[0].rstrip("\r")[:30]
    while width(line) > 30:
        line = line[:-1]
    return line


def project_catalog(raw: dict, scene: str) -> dict:
    """Keep only fields needed by the editor and binding checks."""
    if (
        type(raw) is not dict
        or raw.get("scene") != scene
        or not identifier(raw.get("version"))
        or type(raw.get("nodes")) is not list
        or type(raw.get("panel_menu")) is not dict
    ):
        raise CatalogError("适配器返回的目录不完整，请检查适配器版本。")
    menu = raw["panel_menu"]
    if (
        menu.get("kind") != "panel_menu"
        or menu.get("id") != MENU_ID
        or menu.get("scene") != scene
        or menu.get("executable") is not False
    ):
        raise CatalogError("适配器缺少有效的菜单展示项。")
    nodes = {}
    for node in [*raw["nodes"], menu]:
        if (
            type(node) is not dict
            or not identifier(node.get("id"))
            or node["id"] in nodes
            or not identifier(node.get("command"))
            or type(node.get("description")) is not str
            or type(node.get("enabled")) is not bool
        ):
            raise CatalogError("目录中的指令数据无效或重复。")
        binding = node.get("binding")
        if binding is not None and (type(binding) is not str or not HASH.fullmatch(binding)):
            raise CatalogError("指令来源指纹无效。")
        nodes[node["id"]] = {
            "command": node["command"],
            "description": short_description(node["description"]),
            "enabled": node["enabled"],
            "system": node.get("system") is True,
            "binding": binding if node is not menu else None,
        }
    return {"version": raw["version"], "nodes": nodes}


def _items(catalog: dict, draft: dict) -> tuple[list, dict]:
    nodes = catalog["nodes"]
    choice = draft["selection"]
    if draft["intent"]["menu_only"]:
        selected = []
    elif choice["mode"] == "default":
        selected = [key for key, n in nodes.items() if n["enabled"] and n["system"]]
    else:
        selected = choice["selected"]
    ids = [key for key in selected if key != MENU_ID] + [MENU_ID]
    if len(ids) > MAX_ITEMS:
        raise CatalogError("含菜单入口最多 20 项，请减少指令或改用自定义选择。")
    items, bindings = [], {}
    for key in ids:
        node = nodes.get(key)
        if not node or not node["enabled"]:
            raise CatalogError("所选指令在当前范围内不可用，请检查路由配置和插件状态。")
        if width(node["command"]) > 14:
            raise CatalogError(f"指令名超过 14 个字符：{node['command']}")
        if key != MENU_ID:
            if not node["binding"]:
                raise CatalogError("所选指令缺少来源指纹。")
            bindings[key] = node["binding"]
        items.append({"id": key, "name": node["command"], "desc": node["description"]})
    return items, bindings


def build_plan(catalogs: list[dict], draft: dict) -> dict:
    """Compare rendered shortcuts and source identities across the entire scope."""
    items, bindings = _items(catalogs[0], draft)
    for variant in catalogs[1:]:
        if _items(variant, draft) != (items, bindings):
            raise CatalogError("不同会话的指令、前缀或来源不一致，请缩小范围。")
    return {
        "items": items,
        "bindings": bindings,
        "versions": [catalog["version"] for catalog in catalogs],
    }
