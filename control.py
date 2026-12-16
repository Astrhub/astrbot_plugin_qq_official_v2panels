"""Dashboard-only endpoints for the local panel editor."""

import asyncio
import hmac
import json
import secrets
import sqlite3
import time

from astrbot.api import logger
from astrbot.api.star import ServiceUnavailableError
from astrbot.api.web import json_response, request

from .catalog import CatalogError
from .migration import MAX_SNAPSHOT, SnapshotRejected, parse_snapshot
from .store import PanelStoreError, PanelWriteDisabled, RevisionConflict

NAME = "astrbot_plugin_qq_official_v2panels"
ROUTES = ("bootstrap", "load", "preview", "save", "import", "reserve", "release", "reconcile", "publish", "detach", "dismiss_legacy")
SLOW_ROUTES = {"publish", "reconcile", "detach", "dismiss_legacy"}
HEADERS = {"Cache-Control": "no-store"}


def error(code: str, message: str, status: int):
    return json_response(
        {"status": "error", "code": code, "message": message},
        status_code=status,
        headers=HEADERS,
    )


class Control:
    def __init__(self, plugin):
        self.plugin = plugin
        self.secret = secrets.token_bytes(32)
        self.handlers = []

    def register(self) -> None:
        ctx = self.plugin.context
        paths = {f"/{NAME}/{op}": op for op in ROUTES}
        if any(route[0] in paths for route in ctx.registered_web_apis):
            raise RuntimeError("指令面板管理路由已被占用。")
        for path, operation in paths.items():
            async def handle(op=operation):
                return await self.handle(op)

            method = "GET" if operation == "bootstrap" else "POST"
            ctx.register_web_api(path, handle, [method], "QQ 指令面板工作区")
            self.handlers.append(handle)

    def close(self) -> None:
        routes = self.plugin.context.registered_web_apis
        routes[:] = [route for route in routes if route[1] not in self.handlers]
        self.handlers.clear()
        self.secret = None

    def _csrf(self, user: str, expiry: int) -> str:
        signature = hmac.digest(self.secret, f"{user}:{expiry}".encode(), "sha256")
        return f"{expiry}.{signature.hex()}"

    async def handle(self, operation: str):
        try:
            if not self.secret:
                return error("stopped", "工作区已关闭。", 503)
            user = request.username
            dashboard = self.plugin.context.get_config().get("dashboard") or {}
            if not user or request.plugin_name != NAME or user != dashboard.get("username"):
                return error("forbidden", "请使用 Dashboard 管理员账号登录。", 403)
            if not self.plugin.enabled:
                return error("disabled", "请先在插件配置中启用工作区。", 403)
            workspace = self.plugin.workspace
            if workspace is None:
                return error("not_ready", "适配器尚未就绪，请检查版本和服务绑定。", 503)
            async with asyncio.timeout(30 if operation in SLOW_ROUTES else 15):
                if operation == "bootstrap":
                    instances = await workspace.instances()
                    result = {
                        "csrf": self._csrf(user, int(time.time()) + 900),
                        "instances": [
                            {"id": i.platform_id, "stamp": workspace.stamp(i)} for i in instances
                        ],
                    }
                else:
                    limit = MAX_SNAPSHOT * 2 + 8192
                    header = request.headers.get("content-length")
                    if header is not None:
                        try:
                            length = int(header)
                        except (TypeError, ValueError):
                            return error("request_size", "请求长度无效或超过限制。", 413)
                        if not 0 < length <= limit:
                            return error("request_size", "请求长度无效或超过限制。", 413)
                    raw = await request.body()
                    if not 0 < len(raw) <= limit:
                        return error("request_size", "请求长度无效或超过限制。", 413)
                    body = json.loads(raw)
                    if type(body) is not dict:
                        return error("invalid_request", "请求必须为 JSON 对象。", 400)
                    token = body.get("csrf")
                    if not self._valid_token(user, token):
                        return error("csrf_expired", "页面已过期，请刷新后重试。", 403)
                    instance = await workspace.resolve(body.get("platform_id"), body.get("stamp"))
                    scene = body.get("scene")
                    if operation == "load":
                        result = await workspace.load(instance, scene)
                    elif operation == "import":
                        if body.get("confirm") is not True:
                            return error("confirmation_required", "请确认导入四个场景。", 400)
                        snapshot = parse_snapshot(body.get("snapshot"))
                        result = workspace.store.import_snapshot(instance, snapshot)
                    elif operation in {"reserve", "release", "reconcile", "publish", "detach", "dismiss_legacy"}:
                        result = await workspace.coordinate(instance, scene, operation, body)
                    else:
                        result = await workspace.preview(instance, scene, body, save=operation == "save")
            return json_response(result, headers=HEADERS)
        except PanelWriteDisabled as exc:
            return error("panel_writes_disabled", str(exc), 403)
        except RevisionConflict as exc:
            return error("conflict", str(exc), 409)
        except (CatalogError, SnapshotRejected) as exc:
            return error("invalid_panel", str(exc), 400)
        except PanelStoreError as exc:
            return error("unavailable", str(exc), 503)
        except (ValueError, RecursionError, OverflowError):
            return error("invalid_request", "请检查 JSON 格式和字段类型。", 400)
        except sqlite3.Error as exc:
            logger.error("QQ panel storage error: %s", type(exc).__name__)
            return error("storage_error", "本地存储不可用，请检查插件数据目录。", 503)
        except (TimeoutError, ServiceUnavailableError):
            return error("not_ready", "适配器服务暂不可用，请刷新。", 503)
        except Exception as exc:
            logger.error("QQ panel %s failed: %s", operation, type(exc).__name__)
            return error("service_error", "读取失败，请检查适配器与平台状态。", 503)

    def _valid_token(self, user: str, token) -> bool:
        if type(token) is not str or len(token) > 96 or not token.isascii() or not self.secret:
            return False
        expiry = token.partition(".")[0]
        return (
            expiry.isdigit()
            and time.time() < int(expiry) <= time.time() + 901
            and hmac.compare_digest(token, self._csrf(user, int(expiry)))
        )
