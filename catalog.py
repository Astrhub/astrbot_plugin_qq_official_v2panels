"""Validate QQ command catalogs and build local panel plans."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any


MAX_ITEMS = 20
MAX_TARGETS = 20


class CatalogError(ValueError):
    """Raised when a catalog cannot produce a safe local plan."""


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _catalogs(routed: dict) -> tuple[dict, list[dict]]:
    if not isinstance(routed, dict):
        raise CatalogError("catalog_response_invalid")
    primary = routed.get("primary")
    variants = routed.get("variants")
    if not isinstance(primary, dict) or not isinstance(variants, list) or not variants:
        raise CatalogError("catalog_response_invalid")
    catalogs = [item for item in variants if isinstance(item, dict)]
    if not catalogs:
        raise CatalogError("catalog_response_invalid")
    if primary not in catalogs:
        catalogs.insert(0, primary)
    return primary, catalogs


def _nodes(catalog: dict) -> list[dict]:
    nodes = catalog.get("nodes")
    if not isinstance(nodes, list) or len(nodes) > 4096:
        raise CatalogError("catalog_nodes_invalid")
    result = []
    identities = set()
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str):
            raise CatalogError("catalog_node_invalid")
        identity = node["id"]
        if identity in identities:
            raise CatalogError("catalog_node_duplicate")
        identities.add(identity)
        result.append(node)
    return result


def _targets(target_type: str, targets: list[str] | None) -> list[str]:
    if target_type not in {"all", "specific"}:
        raise CatalogError("target_type_invalid")
    if targets is None:
        targets = []
    if not isinstance(targets, list) or len(targets) > MAX_TARGETS:
        raise CatalogError("targets_invalid")
    if any(
        type(target) is not str or not target or len(target) > 256 for target in targets
    ):
        raise CatalogError("targets_invalid")
    if len(set(targets)) != len(targets):
        raise CatalogError("targets_duplicate")
    if target_type == "all" and targets:
        raise CatalogError("targets_not_allowed")
    if target_type == "specific" and not targets:
        raise CatalogError("targets_required")
    return list(targets)


def build_plan(
    routed: dict,
    selected: list[str],
    *,
    target_type: str = "all",
    targets: list[str] | None = None,
    menu_only: bool = False,
) -> dict:
    """Build a local, non-publishing plan from routed command catalogs."""
    if not isinstance(selected, list) or len(selected) > MAX_ITEMS:
        raise CatalogError("selected_invalid")
    if any(type(item) is not str or not item for item in selected):
        raise CatalogError("selected_invalid")
    if len(set(selected)) != len(selected):
        raise CatalogError("selected_duplicate")
    if type(menu_only) is not bool:
        raise CatalogError("menu_only_invalid")

    primary, catalogs = _catalogs(routed)
    scene = primary.get("scene")
    if not isinstance(scene, str) or not scene:
        raise CatalogError("catalog_scene_invalid")
    target_list = _targets(target_type, targets)

    by_id: dict[str, list[dict]] = {}
    for catalog in catalogs:
        for node in _nodes(catalog):
            by_id.setdefault(node["id"], []).append(node)

    selected_nodes = []
    for identity in selected:
        matches = by_id.get(identity, [])
        if not matches:
            raise CatalogError(f"command_unavailable:{identity}")
        bindings = {node.get("binding") for node in matches}
        if len(bindings) > 1:
            raise CatalogError(f"catalog_conflict:{identity}")
        node = next(
            (item for item in matches if item.get("scene", scene) == scene), matches[0]
        )
        if node.get("enabled") is False:
            raise CatalogError(f"command_disabled:{identity}")
        if node.get("kind") == "panel_menu":
            if not menu_only:
                raise CatalogError(f"menu_only_required:{identity}")
        elif not isinstance(node.get("binding"), str) or not node["binding"]:
            raise CatalogError(f"command_unbound:{identity}")
        selected_nodes.append(copy.deepcopy(node))

    versions = sorted(
        {
            catalog.get("version")
            for catalog in catalogs
            if isinstance(catalog.get("version"), str)
        }
    )
    if not versions:
        raise CatalogError("catalog_version_invalid")
    body = {
        "schema_version": 1,
        "scene": scene,
        "target_type": target_type,
        "targets": target_list,
        "menu_only": menu_only,
        "selected": selected_nodes,
        "catalog_versions": versions,
    }
    return {**body, "fingerprint": _fingerprint(body)}


def preview_plan(plan: dict) -> dict:
    """Return display data without exposing catalog internals beyond selected nodes."""
    if not isinstance(plan, dict) or not isinstance(plan.get("selected"), list):
        raise CatalogError("plan_invalid")
    return {
        "scene": plan.get("scene"),
        "target_type": plan.get("target_type"),
        "targets": copy.deepcopy(plan.get("targets", [])),
        "menu_only": plan.get("menu_only") is True,
        "fingerprint": plan.get("fingerprint"),
        "items": [
            {
                "id": node.get("id"),
                "command": node.get("command"),
                "description": node.get("description"),
                "enabled": node.get("enabled") is not False,
            }
            for node in plan["selected"]
            if isinstance(node, dict)
        ],
    }
