"""Own the command-panel SQLite state without opening adapter databases."""

from __future__ import annotations


import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable


SCENES = ("group", "c2c", "channel", "dm")
MAX_JSON_BYTES = 256_000
SENSITIVE_KEYS = {
    "access_token",
    "app_secret",
    "owner_token",
    "password",
    "secret",
    "token",
}


class PanelStoreError(RuntimeError):
    """Base error for local panel state."""


class RevisionConflict(PanelStoreError):
    """Raised when a draft was changed since it was read."""


class SnapshotRejected(PanelStoreError):
    """Raised when a migration snapshot is not safe to import."""

    def __init__(self, reasons: list[str]):
        self.reasons = tuple(reasons)
        super().__init__(";".join(self.reasons))


def _key(value: str, name: str) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > 256
        or any(ord(char) < 32 for char in value)
    ):
        raise PanelStoreError(f"{name}_invalid")
    return value


def _json(value: Any, name: str) -> str:
    try:
        encoded = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError) as exc:
        raise PanelStoreError(f"{name}_not_json") from exc
    if len(encoded.encode("utf-8")) > MAX_JSON_BYTES:
        raise PanelStoreError(f"{name}_too_large")
    return encoded


def _copy(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _find_sensitive(value: Any, path: str = "snapshot") -> list[str]:
    if isinstance(value, dict):
        reasons = []
        for key, child in value.items():
            if isinstance(key, str) and key.lower() in SENSITIVE_KEYS:
                reasons.append(f"sensitive_field:{path}.{key}")
            reasons.extend(_find_sensitive(child, f"{path}.{key}"))
        return reasons
    if isinstance(value, list):
        reasons = []
        for index, child in enumerate(value):
            reasons.extend(_find_sensitive(child, f"{path}[{index}]"))
        return reasons
    return []


class PanelStore:
    """Persist only this plugin's drafts, catalogs, bindings and import records."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS catalogs (
                robot TEXT NOT NULL,
                scene TEXT NOT NULL,
                body TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (robot, scene)
            );
            CREATE TABLE IF NOT EXISTS drafts (
                robot TEXT NOT NULL,
                scene TEXT NOT NULL,
                revision INTEGER NOT NULL,
                body TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (robot, scene)
            );
            CREATE TABLE IF NOT EXISTS bindings (
                robot TEXT NOT NULL,
                handler TEXT NOT NULL,
                binding TEXT NOT NULL,
                PRIMARY KEY (robot, handler)
            );
            CREATE TABLE IF NOT EXISTS ownership (
                robot TEXT NOT NULL,
                scene TEXT NOT NULL,
                state TEXT NOT NULL,
                enabled INTEGER NOT NULL,
                panel_id TEXT,
                intent TEXT,
                previous TEXT,
                pending TEXT,
                error TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (robot, scene)
            );
            CREATE TABLE IF NOT EXISTS imports (
                robot TEXT PRIMARY KEY,
                snapshot TEXT NOT NULL,
                imported_at REAL NOT NULL
            );
            INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('version', '1');
            """
        )
        self.db.commit()
        self.closed = False

    def _check(self):
        if self.closed:
            raise PanelStoreError("store_closed")

    def _scope(self, robot: str, scene: str):
        self._check()
        robot = _key(robot, "robot")
        scene = _key(scene, "scene")
        if scene not in SCENES:
            raise PanelStoreError("scene_invalid")
        return robot, scene

    def save_catalog(self, robot: str, scene: str, catalog: dict) -> None:
        robot, scene = self._scope(robot, scene)
        encoded = _json(catalog, "catalog")
        now = self.clock()
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO catalogs(robot, scene, body, updated_at) VALUES (?, ?, ?, ?)",
                (robot, scene, encoded, now),
            )

    def get_catalog(self, robot: str, scene: str) -> dict | None:
        robot, scene = self._scope(robot, scene)
        row = self.db.execute(
            "SELECT body FROM catalogs WHERE robot=? AND scene=?", (robot, scene)
        ).fetchone()
        return _copy(json.loads(row["body"])) if row else None

    def save_draft(
        self, robot: str, scene: str, body: dict, *, expected_revision: int
    ) -> int:
        robot, scene = self._scope(robot, scene)
        if type(expected_revision) is not int or expected_revision < 0:
            raise PanelStoreError("revision_invalid")
        encoded = _json(body, "draft")
        now = self.clock()
        with self.db:
            row = self.db.execute(
                "SELECT revision FROM drafts WHERE robot=? AND scene=?", (robot, scene)
            ).fetchone()
            current = row["revision"] if row else 0
            if current != expected_revision:
                raise RevisionConflict(f"expected={expected_revision};actual={current}")
            revision = current + 1
            self.db.execute(
                "INSERT OR REPLACE INTO drafts(robot, scene, revision, body, updated_at) VALUES (?, ?, ?, ?, ?)",
                (robot, scene, revision, encoded, now),
            )
        return revision

    def get_draft(self, robot: str, scene: str) -> dict:
        robot, scene = self._scope(robot, scene)
        row = self.db.execute(
            "SELECT revision, body FROM drafts WHERE robot=? AND scene=?",
            (robot, scene),
        ).fetchone()
        if row is None:
            return {
                "revision": 0,
                "body": {"schema_version": 1, "scene": scene, "items": []},
            }
        return {"revision": row["revision"], "body": _copy(json.loads(row["body"]))}

    def get_bindings(self, robot: str) -> dict[str, str]:
        self._check()
        robot = _key(robot, "robot")
        return {
            row["handler"]: row["binding"]
            for row in self.db.execute(
                "SELECT handler, binding FROM bindings WHERE robot=?", (robot,)
            )
        }

    def ownership(self, robot: str, scene: str) -> dict:
        robot, scene = self._scope(robot, scene)
        row = self.db.execute(
            "SELECT * FROM ownership WHERE robot=? AND scene=?", (robot, scene)
        ).fetchone()
        if row is None:
            return {
                "state": "not_managed",
                "enabled": False,
                "panel_id": None,
                "previous": None,
                "pending": None,
                "error": None,
            }
        return {
            "state": row["state"],
            "enabled": bool(row["enabled"]),
            "panel_id": row["panel_id"],
            "intent": json.loads(row["intent"]) if row["intent"] else None,
            "previous": json.loads(row["previous"]) if row["previous"] else None,
            "pending": json.loads(row["pending"]) if row["pending"] else None,
            "error": json.loads(row["error"]) if row["error"] else None,
        }

    def import_snapshot(self, snapshot: dict) -> dict:
        """Import an explicitly approved, fully migratable adapter snapshot."""
        reasons = _find_sensitive(snapshot)
        if not isinstance(snapshot, dict):
            reasons.append("snapshot_invalid")
        elif snapshot.get("schema_version") != 1:
            reasons.append("snapshot_schema_unsupported")
        platform_id = (
            snapshot.get("platform_id") if isinstance(snapshot, dict) else None
        )
        try:
            platform_id = _key(platform_id, "platform_id")
        except PanelStoreError:
            reasons.append("platform_id_invalid")
        settings = snapshot.get("settings") if isinstance(snapshot, dict) else None
        managed = snapshot.get("managed_panels") if isinstance(snapshot, dict) else None
        bindings = (
            snapshot.get("command_bindings") if isinstance(snapshot, dict) else None
        )
        if not isinstance(settings, dict) or not isinstance(
            settings.get("draft_panels"), dict
        ):
            reasons.append("settings_invalid")
        if not isinstance(managed, dict):
            reasons.append("managed_panels_invalid")
        if not isinstance(bindings, dict) or any(
            type(k) is not str or type(v) is not str for k, v in bindings.items()
        ):
            reasons.append("bindings_invalid")
        if not isinstance(snapshot, dict) or snapshot.get("migratable") is not True:
            reasons.append("snapshot_not_migratable")
        for scene in SCENES:
            item = managed.get(scene) if isinstance(managed, dict) else None
            if (
                not isinstance(item, dict)
                or item.get("migratable") is not True
                or item.get("blockers")
            ):
                reasons.append(f"scene_not_migratable:{scene}")
            if isinstance(settings, dict) and not isinstance(
                settings.get("draft_panels", {}).get(scene), dict
            ):
                reasons.append(f"draft_missing:{scene}")
        if reasons:
            raise SnapshotRejected(sorted(set(reasons)))

        encoded_snapshot = _json(snapshot, "snapshot")
        now = self.clock()
        revision = settings.get("revision", 0)
        if type(revision) is not int or revision < 0:
            raise SnapshotRejected(["revision_invalid"])
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO imports(robot, snapshot, imported_at) VALUES (?, ?, ?)",
                (platform_id, encoded_snapshot, now),
            )
            self.db.execute("DELETE FROM bindings WHERE robot=?", (platform_id,))
            for handler, binding in bindings.items():
                self.db.execute(
                    "INSERT INTO bindings(robot, handler, binding) VALUES (?, ?, ?)",
                    (platform_id, handler, binding),
                )
            for scene in SCENES:
                draft = settings["draft_panels"][scene]
                self.db.execute(
                    "INSERT OR REPLACE INTO drafts(robot, scene, revision, body, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (platform_id, scene, revision, _json(draft, f"draft_{scene}"), now),
                )
                previous = managed[scene].get("previous")
                self.db.execute(
                    "INSERT OR REPLACE INTO ownership(robot, scene, state, enabled, panel_id, intent, previous, pending, error, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        platform_id,
                        scene,
                        "not_managed",
                        0,
                        None,
                        None,
                        _json(previous, f"previous_{scene}")
                        if previous is not None
                        else None,
                        None,
                        None,
                        now,
                    ),
                )
        return {
            "platform_id": platform_id,
            "revision": revision,
            "scenes": list(SCENES),
            "remote_claimed": False,
        }

    def imported_snapshot(self, robot: str) -> dict | None:
        self._check()
        robot = _key(robot, "robot")
        row = self.db.execute(
            "SELECT snapshot FROM imports WHERE robot=?", (robot,)
        ).fetchone()
        return _copy(json.loads(row["snapshot"])) if row else None

    def close(self) -> None:
        if not self.closed:
            self.db.close()
            self.closed = True
