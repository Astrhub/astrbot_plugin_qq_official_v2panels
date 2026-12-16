"""Persist instance drafts, migration evidence and robot-wide panel reservations."""

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .catalog import SCENES, check_draft, default_intent, identifier
from .migration import MAX_SNAPSHOT, validate_snapshot


class PanelStoreError(RuntimeError):
    """The local workspace is unavailable."""


class RevisionConflict(PanelStoreError):
    """The requested write would overwrite local work."""


class PanelWriteDisabled(PanelStoreError):
    """The adapter has not enabled panel writes, so nothing may be sent to QQ."""


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


@dataclass(frozen=True)
class Instance:
    platform_id: str
    appid: str
    environment: str
    generation: str

    def __post_init__(self):
        if not all(identifier(s) for s in (self.platform_id, self.appid, self.generation)):
            raise PanelStoreError("实例标识无效。")
        if self.environment not in ("production", "sandbox"):
            raise PanelStoreError("机器人环境无效。")

    @property
    def key(self) -> str:
        return encode([self.platform_id, self.appid, self.environment])

    @property
    def robot(self) -> str:
        return encode([self.appid, self.environment])

    @property
    def identity(self) -> dict:
        return {"appid": self.appid, "environment": self.environment}


class PanelStore:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, timeout=5)
        self.closed = False
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA busy_timeout=5000")
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS local_drafts (
                    instance TEXT NOT NULL, scene TEXT NOT NULL,
                    revision INTEGER NOT NULL, body TEXT NOT NULL, bindings TEXT NOT NULL,
                    PRIMARY KEY (instance, scene)
                );
                CREATE TABLE IF NOT EXISTS catalog_cache (
                    instance TEXT NOT NULL, scene TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY (instance, scene)
                );
                CREATE TABLE IF NOT EXISTS migrations (
                    instance TEXT PRIMARY KEY, snapshot TEXT NOT NULL, imported_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS confirmed_plans (
                    instance TEXT NOT NULL, scene TEXT NOT NULL,
                    revision INTEGER NOT NULL, fingerprint TEXT NOT NULL,
                    PRIMARY KEY (instance, scene)
                );
                CREATE TABLE IF NOT EXISTS panel_scopes (
                    robot TEXT NOT NULL, scene TEXT NOT NULL, version INTEGER NOT NULL,
                    owner TEXT, body TEXT NOT NULL, PRIMARY KEY (robot, scene)
                );
                CREATE TABLE IF NOT EXISTS migration_dismissals (
                    instance TEXT NOT NULL, scene TEXT NOT NULL, dismissed_at REAL NOT NULL,
                    PRIMARY KEY (instance, scene)
                );
                """
            )
        except sqlite3.Error:
            self.close()
            raise

    def _check(self, scene: str) -> None:
        if self.closed or scene not in SCENES:
            raise PanelStoreError("工作区已关闭或场景无效。")

    def catalog_options(self, instance: Instance, scene: str, catalogs: list[dict]) -> list[dict]:
        """Cache display rows by the ordered versions returned by the live provider."""
        self._check(scene)
        versions = [catalog["version"] for catalog in catalogs]
        row = self.db.execute(
            "SELECT body FROM catalog_cache WHERE instance=? AND scene=?",
            (instance.key, scene),
        ).fetchone()
        if row:
            cached = json.loads(row[0])
            if cached["versions"] == versions:
                return cached["options"]
        options = {}
        for catalog in catalogs:
            for key, node in catalog["nodes"].items():
                if node["enabled"] and node["binding"]:
                    options.setdefault(key, {
                        "id": key, "name": node["command"], "desc": node["description"],
                    })
        data = {"versions": versions, "options": list(options.values())}
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO catalog_cache VALUES (?, ?, ?)",
                (instance.key, scene, encode(data)),
            )
        return data["options"]

    def get_draft(self, instance: Instance, scene: str) -> dict:
        self._check(scene)
        row = self.db.execute(
            "SELECT revision, body, bindings FROM local_drafts WHERE instance=? AND scene=?",
            (instance.key, scene),
        ).fetchone()
        if row is None:
            return {
                "revision": 0,
                "body": {
                    "selection": {"mode": "custom", "selected": []},
                    "intent": default_intent(),
                },
                "bindings": {},
            }
        return {"revision": row[0], "body": json.loads(row[1]), "bindings": json.loads(row[2])}

    def save_draft(self, instance: Instance, scene: str, draft: dict, bindings: dict,
                   revision: int, *, fingerprint: str | None = None) -> int:
        self._check(scene)
        check_draft(scene, draft)
        if type(revision) is not int or revision < 0:
            raise PanelStoreError("草稿版本无效。")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.get_draft(instance, scene)["revision"] != revision:
                raise RevisionConflict("草稿已变更，请刷新后再编辑。")
            self.db.execute(
                "INSERT OR REPLACE INTO local_drafts VALUES (?, ?, ?, ?, ?)",
                (instance.key, scene, revision + 1, encode(draft), encode(bindings)),
            )
            if fingerprint is not None:
                self.db.execute(
                    "INSERT OR REPLACE INTO confirmed_plans VALUES (?, ?, ?, ?)",
                    (instance.key, scene, revision + 1, fingerprint),
                )
        return revision + 1

    def import_snapshot(self, instance: Instance, snapshot: dict) -> dict:
        """Seed all four drafts once; retain old bindings as evidence, not consent."""
        validate_snapshot(snapshot, instance.platform_id, instance.identity)
        data = encode(snapshot)
        if len(data.encode()) > MAX_SNAPSHOT:
            raise PanelStoreError("快照超过 1 MiB。")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute(
                "SELECT 1 FROM local_drafts WHERE instance=? UNION ALL "
                "SELECT 1 FROM migrations WHERE instance=? LIMIT 1",
                (instance.key, instance.key),
            ).fetchone():
                raise RevisionConflict("当前实例已有草稿或迁移记录，不能覆盖。")
            self.db.execute(
                "INSERT INTO migrations VALUES (?, ?, ?)", (instance.key, data, time.time())
            )
            for scene in SCENES:
                draft = {
                    "selection": snapshot["settings"]["draft_panels"][scene],
                    "intent": snapshot["managed_panels"][scene]["intent"] or default_intent(),
                }
                self.db.execute(
                    "INSERT INTO local_drafts VALUES (?, ?, 1, ?, '{}')",
                    (instance.key, scene, encode(draft)),
                )
        return {"revision": 1, "scenes": list(SCENES), "remote_claimed": False}

    def imported_snapshot(self, instance: Instance) -> dict | None:
        if self.closed:
            raise PanelStoreError("工作区已关闭。")
        row = self.db.execute(
            "SELECT snapshot FROM migrations WHERE instance=?", (instance.key,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def has_active_legacy_snapshot(self, instance: Instance, scene: str) -> bool:
        self._check(scene)
        row = self.db.execute(
            "SELECT snapshot FROM migrations WHERE instance=?", (instance.key,)
        ).fetchone()
        if not row or not json.loads(row[0])["managed_panels"][scene]["panel_id"]:
            return False
        dismissed = self.db.execute(
            "SELECT 1 FROM migration_dismissals WHERE instance=? AND scene=?",
            (instance.key, scene),
        ).fetchone()
        return dismissed is None

    def dismiss_legacy_snapshot(self, instance: Instance, scene: str) -> None:
        self._check(scene)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "INSERT OR REPLACE INTO migration_dismissals VALUES (?, ?, ?)",
                (instance.key, scene, time.time()),
            )

    def confirmed_plan(self, instance: Instance, scene: str, revision: int) -> str | None:
        self._check(scene)
        row = self.db.execute(
            "SELECT fingerprint FROM confirmed_plans WHERE instance=? AND scene=? AND revision=?",
            (instance.key, scene, revision),
        ).fetchone()
        return row[0] if row else None

    def scope(self, instance: Instance, scene: str) -> dict:
        self._check(scene)
        row = self.db.execute(
            "SELECT version, owner, body FROM panel_scopes WHERE robot=? AND scene=?",
            (instance.robot, scene),
        ).fetchone()
        if row is None:
            return {"version": 0, "owner": None}
        return {**json.loads(row[2]), "version": row[0], "owner": row[1]}

    def save_scope(self, instance: Instance, scene: str, before: dict, changes: dict | None,
                   *, draft_revision: int | None = None) -> dict:
        """Commit one transition only if its owner, version and draft are still current."""
        self._check(scene)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.scope(instance, scene)
            if current != before or current["owner"] not in (None, instance.platform_id):
                raise RevisionConflict("本地预留已变更或属于其他实例，请刷新。")
            if draft_revision is not None and self.get_draft(instance, scene)["revision"] != draft_revision:
                raise RevisionConflict("草稿已变更，请刷新后再操作。")
            version = current.pop("version") + 1
            current.pop("owner")
            # Keep the version after release so stale pages cannot reclaim the slot.
            owner = instance.platform_id if changes is not None else None
            state = current | changes if changes is not None else {}
            data = encode(state)
            if len(data.encode()) > 256 * 1024:
                raise PanelStoreError("面板状态超过本地记录上限。")
            self.db.execute(
                "INSERT OR REPLACE INTO panel_scopes VALUES (?, ?, ?, ?, ?)",
                (instance.robot, scene, version, owner, data),
            )
        return {**state, "version": version, "owner": owner}

    def close(self) -> None:
        if not self.closed:
            self.db.close()
            self.closed = True
