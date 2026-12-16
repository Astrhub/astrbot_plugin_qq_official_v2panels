"""Exercise real transport ingress, service binding and both Dashboard APIs."""

import asyncio
import json
import os
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import aiohttp
import httpx
import jwt
import pytest
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

NAME = "astrbot_plugin_qq_official_v2panels"
ADAPTER = "astrbot_plugin_qq_official_v2adapter"
API = "/api/v1/plugins/extensions/" + NAME
LEGACY = "/api/v1/plugins/extensions/" + ADAPTER
ADMIN = "fixture-admin"


def chat(name):
    return {
        "op": 0, "t": "GROUP_AT_MESSAGE_CREATE", "s": 2, "id": "event-" + name,
        "d": {
            "id": "message-" + name, "author": {"member_openid": "user-1"},
            "group_openid": "001-" + name, "content": "/sid", "message_type": 0,
            "timestamp": datetime.now(UTC).isoformat(),
        },
    }


@asynccontextmanager
async def upstream(monkeypatch):
    calls = []
    panels = {}

    async def local(request):
        calls.append((request.method, request.path))
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "fixture", "expires_in": 7200})
        if request.path in ("/v2/groups/001-ws/info", "/v2/groups/001-hook/info"):
            return web.json_response({
                "group_openid": request.path.split("/")[3], "group_name": "Fixture group",
            })
        if request.path.startswith("/v2/panels"):
            appid = request.headers["X-Union-Appid"]
            assert appid in ("fixture-hook", "fixture-ws")
            if request.method == "POST":
                assert request.path == "/v2/panels"
                panel_id = "0001" if appid == "fixture-ws" else "0002"
                assert panel_id not in panels
                data = await request.json()
                assert all(set(item) == {"name", "type", "desc", "only_admin"} for item in data["panel"]["items"])
                panels[panel_id] = dict(data, panel_id=panel_id, version=1)
                if appid == "fixture-hook":
                    return web.json_response({"code": 50001}, status=500)
                return web.json_response({"panel_id": panel_id})
            if request.method == "PUT":
                assert appid == "fixture-ws" and request.path == "/v2/panels/0001"
                data = await request.json()
                assert set(data) == {"panel"}
                assert [item["name"] for item in data["panel"]["items"]] == ["/v2menu"]
                panels["0001"].update(data, version=2)
                return web.json_response({"version": 2})
            assert request.method == "GET"
            if request.path == "/v2/panels":
                assert request.query["limit"] == "50"
                first = "cursor" not in request.query
                assert first or request.query["cursor"] == "next+page"
                return web.json_response({
                    "records": [{"scope": request.query["scope"],
                                 "panel_id": request.query["scope"] + ("-01" if first else "-02")}],
                    "is_end": not first, "next_cursor": "next+page" if first else "",
                })
            assert appid == "fixture-ws" and request.path == "/v2/panels/0001"
            return web.json_response(panels["0001"])
        if request.path == "/gateway/bot":
            return web.json_response({
                "url": base.replace("http:", "ws:") + "/gateway-session",
                "shards": 1,
                "session_start_limit": {
                    "total": 50, "remaining": 50, "max_concurrency": 5, "reset_after": 60000,
                },
            })
        if request.path == "/gateway-session":
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({"op": 10, "d": {"heartbeat_interval": 45000}})
            assert (await ws.receive_json())["op"] == 2
            await ws.send_json({"op": 0, "s": 1, "t": "READY", "d": {
                "session_id": "fixture-session", "user": {"id": "bot"},
            }})
            await ws.send_json(chat("ws"))
            async for frame in ws:
                if frame.type == aiohttp.WSMsgType.TEXT and frame.json()["op"] == 1:
                    await ws.send_json({"op": 11})
            return ws
        raise AssertionError(request.path)

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", local)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = f"http://127.0.0.1:{runner.addresses[0][1]}"
    request = aiohttp.ClientSession._request

    async def route(session, method, url, **kwargs):
        parts = urlsplit(str(url))
        if parts.hostname == "api.bot.qq.com":
            assert parts.scheme == "https"
            url = base + parts.path + ("?" + parts.query if parts.query else "")
        return await request(session, method, url, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "_request", route)
    try:
        yield calls, panels
    finally:
        await runner.cleanup()


async def enter_webhook(client, config):
    body = json.dumps(chat("hook")).encode()
    now = str(int(time.time()))
    key = Ed25519PrivateKey.from_private_bytes(config["secret"].encode())
    response = await client.post(
        "/api/platform/webhook/" + config["webhook_uuid"], content=body,
        headers={
            "X-Bot-Appid": config["appid"], "X-Signature-Timestamp": now,
            "X-Signature-Ed25519": key.sign(now.encode() + body).hex(),
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 200 and response.json() == {"op": 12}


async def mutate(client, name, headers, patch):
    """Save and apply one adapter settings patch through the real management routes."""
    params = {"platform_id": name, "scene": "group"}
    boot = (await client.get(LEGACY + "/bootstrap", headers=headers)).json()
    config = (await client.get(LEGACY + "/config", params=params, headers=headers)).json()
    for action in ("save", "apply"):
        result = await client.post(LEGACY + "/config/mutate", headers=headers, json={
            **params, "operation": action, "csrf": boot["csrf"], "confirm": True,
            "confirm_bindings": True, "patch": patch, "revision": config["revision"],
            "fingerprint": config["fingerprint"],
        })
        assert result.status_code == 200, result.json().get("code")
        config = result.json()
    return config


async def export_snapshot(client, name, headers):
    params = {"platform_id": name, "scene": "group"}
    catalog = (await client.get(LEGACY + "/commands", params=params, headers=headers)).json()
    sid = next(node for node in catalog["nodes"] if node["command"] == "/sid")
    await mutate(client, name, headers, {"panels": {"group": {"mode": "custom", "selected": [sid["id"]]}}})
    export = await client.get(LEGACY + "/panels/export", params=params, headers=headers)
    assert export.status_code == 200
    assert export.json()["command_bindings"] == {sid["id"]: sid["binding"]}
    return export.json()


def editor_api(client, headers, session):
    async def post(action, code=200, **fields):
        response = await client.post(API + "/" + action, headers=headers, json=session | fields)
        assert response.status_code == code, (action, response.status_code, response.json().get("message"))
        assert "owner_token" not in response.text
        return response.json()

    return post


async def exercise_editor(client, headers, session, name, path):
    post = editor_api(client, headers, session)

    await post("load", 403, csrf="invalid")
    await post("load", 409, stamp="stale")
    await post("load", 400, scene="unknown")
    for scene in ("group", "c2c", "channel", "dm"):
        assert (await post("load", scene=scene))["revision"] == 0
    snapshot = await export_snapshot(client, name, headers)
    data = json.dumps(snapshot)
    await post("import", 400, snapshot=data)
    await post("import", 400, snapshot="[]", confirm=True)
    await post("import", 400, snapshot=json.dumps(snapshot | {"platform_id": "other"}), confirm=True)
    if name == "hook" and os.environ.get("PANEL_BROWSER"):
        from browser import exercise_browser

        await exercise_browser(client, headers, path, data, "gate")
    else:
        result = await post("import", snapshot=data, confirm=True)
        assert not result["remote_claimed"]
    await post("import", 409, snapshot=data, confirm=True)
    loaded = await post("load")
    draft = loaded["draft"]
    assert draft["selection"] == snapshot["settings"]["draft_panels"]["group"]
    assert not loaded["confirmed"]
    assert not loaded["scope"]["can_reserve"]
    await post("reserve", 409, revision=1, version=0, confirm=True)
    assert any(n["name"] == "/sid" for n in loaded["catalog"])
    body = {"revision": 1, "draft": draft}
    draft["intent"].update(target_type="specific", targets=["001-other"])
    await post("preview", 400, **body)
    draft["intent"]["targets"] = ["001-" + name]
    plan = await post("preview", **body)
    assert [item["name"] for item in plan["items"]] == ["/sid", "/v2menu"]
    assert plan["changed"] == draft["selection"]["selected"]
    await post("save", 409, **body, preview_id=plan["preview_id"])
    body.update(preview_id=plan["preview_id"], confirm=True)
    responses = await asyncio.gather(*(
        client.post(API + "/save", headers=headers, json=session | body) for _ in range(2)
    ))
    assert sorted(r.status_code for r in responses) == [200, 409]
    saved = await post("load")
    assert saved["revision"] == 2 and saved["confirmed"] == draft["selection"]["selected"]
    export = await client.get(LEGACY + "/panels/export", params={"platform_id": name}, headers=headers)
    assert export.json() == snapshot
    params = {"version": 0, "revision": 2}
    await post("reserve", 400, **params, confirm=1)
    await post("reserve", 403, **params, csrf="invalid", confirm=True)
    await post("reserve", 409, **params, stamp="old", confirm=True)
    await post("reconcile", 400, **params, scene="unknown")
    seen = await post("reconcile", **params)
    assert seen["state"] == "free" and seen["count"] == 2 and seen["version"] == 0
    responses = await asyncio.gather(*(
        client.post(API + "/reserve", headers=headers, json=session | params | {"confirm": True})
        for _ in range(2)
    ))
    assert sorted(response.status_code for response in responses) == [200, 409]
    reserved = (await post("load"))["scope"]
    assert reserved["state"] == "reserved" and reserved["revision"] == 2
    await post("release", 409, **params, confirm=True)


@asynccontextmanager
async def legacy(lifecycle, appid, scenes=(), operations=()):
    """Leave legacy managed-panel rows and unresolved ledger operations in the real adapter stores."""
    adapter = lifecycle.star_context.get_registered_star(ADAPTER).star_cls
    robot = json.dumps([appid, "production"], separators=(",", ":"))
    db = adapter.messages.db
    base = {"state": "paused", "enabled": False, "platform_id": None, "panel_id": None,
            "previous": None, "pending": None, "error": None}
    for scene, fields in scenes:
        db.execute("INSERT OR REPLACE INTO panels VALUES(?,?,?)", (robot, scene, json.dumps(base | fields)))
    for op_id, state in operations:
        db.execute("INSERT INTO extension_ops VALUES(?,?,?,?,?,?,NULL,NULL,NULL)",
                   (robot, op_id, "panel_sync", "binding", state, 0))
    db.commit()
    try:
        yield
    finally:
        db.execute("DELETE FROM panels WHERE robot=? AND scene IN ('group','c2c','channel','dm')", (robot,))
        for op_id, _ in operations:
            db.execute("DELETE FROM extension_ops WHERE robot=? AND op_id=?", (robot, op_id))
        db.commit()


def publish_body(scope, revision):
    return {"version": scope["version"], "revision": revision, "fingerprint": scope["fingerprint"],
            "confirm_publish": True}


async def publish_gates(client, headers, session, scope, revision, lifecycle):
    """Exercise every publish gate against the real adapter before any write reaches QQ."""
    post = editor_api(client, headers, session)
    body = publish_body(scope, revision)
    await post("publish", 400, **body | {"confirm_publish": False})
    await post("publish", 403, **body | {"csrf": "invalid"})
    assert (await post("publish", 403, **body))["code"] == "panel_writes_disabled"
    assert (await post("load"))["scope"]["publish_blockers"] == ["panel_writes_disabled"]
    await mutate(client, session["platform_id"], headers, {"extensions": {"panel_writes": True}})
    opened = (await post("load"))["scope"]
    assert opened["publish_blockers"] == [] and opened["can_publish"] and opened["panel_writes"]
    async with legacy(lifecycle, "fixture-" + session["platform_id"], scenes=[("group", {"enabled": True})]):
        assert (await post("publish", 409, **body))["code"] == "conflict"
        assert (await post("load"))["scope"]["publish_blockers"] == ["legacy_scope_enabled"]
    async with legacy(lifecycle, "fixture-" + session["platform_id"], operations=[("op-fixture", "unknown")]):
        assert (await post("publish", 409, **body))["code"] == "conflict"
        assert (await post("load"))["scope"]["publish_blockers"] == ["unresolved_legacy_op"]
    async with legacy(lifecycle, "fixture-" + session["platform_id"],
                      scenes=[("group", {"state": "synced", "panel_id": "0003"})]):
        assert (await post("publish", 409, **body))["code"] == "conflict"
        assert (await post("load"))["scope"]["publish_blockers"] == ["legacy_panel_present"]
    assert (await post("load"))["scope"]["can_publish"]


async def check_receipt(client, headers, item, csrf, op_id, panels, workspace):
    session = {"platform_id": item["id"], "scene": "group", "stamp": item["stamp"], "csrf": csrf}
    loaded = (await client.post(API + "/load", headers=headers, json=session)).json()
    scope = loaded["scope"]
    post = editor_api(client, headers, session)
    if item["id"] == "hook":
        assert scope["operation_id"] == op_id and scope["state"] == "unknown"
        for action in ("reserve", "release"):
            await post(action, 409, confirm=True, version=scope["version"], revision=2)
        checked = await post("reconcile", revision=2, version=scope["version"],
                             operation_id="ignored", panel_id="unrelated")
        assert checked["state"] == "unknown" and checked["operation_id"] == op_id
        again = await post("reconcile", revision=2, version=checked["version"])
        assert again["state"] == "unknown" and again["operation_id"] == op_id
        return

    assert scope["state"] == "synced" and scope["has_panel"] and not scope["operation_id"]
    instance = await workspace.resolve(item["id"], item["stamp"])
    store = workspace.store
    original_remark = panels["0001"]["panel"]["remark"]
    assert store.scope(instance, "group")["panel_id"] == "0001"
    draft = loaded["draft"]
    draft["intent"]["menu_only"] = True
    current = {"revision": 2, "version": scope["version"]}

    async def revise(selection):
        draft["selection"] = selection
        plan = await post("preview", draft=draft, revision=current["revision"])
        saved = await post("save", draft=draft, revision=current["revision"], confirm=True,
                           preview_id=plan["preview_id"])
        reserved = await post("reserve", confirm=True, revision=saved["revision"], version=current["version"])
        assert reserved["state"] == "reserved" and reserved["can_publish"] and reserved["has_panel"]
        current.update(revision=saved["revision"], version=reserved["version"])
        return reserved

    reserved = await revise(draft["selection"])
    panels["0001"]["panel"]["remark"] = "external change"
    paused = await post("publish", **publish_body(reserved, current["revision"]))
    assert paused["state"] == "panel_drift" and not paused["can_publish"] and paused["has_panel"]
    panels["0001"]["panel"]["remark"] = original_remark
    restored = await post("reconcile", revision=current["revision"], version=paused["version"])
    assert restored["state"] == "reserved" and restored["can_publish"]
    current["version"] = restored["version"]
    updated = await post("publish", **publish_body(await revise({"mode": "custom", "selected": []}),
                                                   current["revision"]))
    assert updated["state"] == "synced" and updated["operation_id"] is None and updated["has_panel"]
    current["version"] = updated["version"]
    assert panels["0001"]["version"] == 2
    previous = store.scope(instance, "group")["previous"]
    assert previous["panel"]["remark"] == original_remark
    assert [item["name"] for item in previous["panel"]["items"]] == ["/v2menu"]
    unchanged = await post("publish", **publish_body(await revise({"mode": "custom", "selected": []}),
                                                     current["revision"]))
    assert unchanged["state"] == "synced" and unchanged["has_panel"]


@pytest.mark.asyncio
async def test_real_host(monkeypatch):
    import astrbot
    from astrbot.core import LogBroker, astrbot_config, db_helper, html_renderer
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
    from astrbot.dashboard.server import AstrBotDashboard

    root = Path("/work/data/plugins")
    root.mkdir(exist_ok=True, parents=True)
    with ZipFile("/opt/adapter.zip") as archive:
        archive.extractall(root)
    shutil.copytree(Path("/plugins") / NAME, root / NAME)
    configs = [
        {"id": name, "type": kind, "enable": True, "appid": "fixture-" + name,
         "secret": secrets.token_hex(16), "webhook_uuid": str(uuid4())}
        for name, kind in [("ws", "qq_official_v2"), ("hook", "qq_official_v2_webhook")]
    ]
    astrbot_config["platform"] = configs
    astrbot_config["provider"] = []
    astrbot_config["dashboard"].update(username=ADMIN, jwt_secret=secrets.token_urlsafe(40))
    astrbot_config.save_config()
    lifecycle = AstrBotCoreLifecycle(LogBroker(), db_helper)
    original = set(asyncio.all_tasks())
    async with upstream(monkeypatch) as (calls, panels):
        try:
            await asyncio.wait_for(lifecycle.initialize(), timeout=60)
            assert not lifecycle.plugin_manager.failed_plugin_dict, lifecycle.plugin_manager.failed_plugin_dict.keys()
            dashboard = AstrBotDashboard(lifecycle, db_helper, lifecycle.dashboard_shutdown_event)
            hook = lifecycle.star_context.get_platform_inst("hook")
            await asyncio.wait_for(hook.ready.wait(), 5)

            def auth(**fields):
                claims = {"username": ADMIN, "exp": int(time.time()) + 600, **fields}
                token = jwt.encode(claims, dashboard._jwt_secret, algorithm="HS256")
                return {"Authorization": f"Bearer {token}"}

            headers = auth()
            async with httpx.AsyncClient(
                base_url="http://testserver", transport=httpx.ASGITransport(app=dashboard.asgi_app)
            ) as client:
                await enter_webhook(client, configs[1])
                seen = set()
                for _ in configs:
                    event = await asyncio.wait_for(lifecycle.event_queue.get(), 8)
                    seen.add(event.get_platform_id())
                    event.delivery_finished()
                assert seen == {"hook", "ws"}
                assert (await client.get(API + "/bootstrap")).status_code == 401
                for invalid in (auth(username="another"), auth(token_type="plugin_page_asset"), auth(exp=1)):
                    assert (await client.get(API + "/bootstrap", headers=invalid)).status_code in (401, 403)
                page = await client.get("/api/v1/plugins/page", headers=headers,
                                        params={"plugin_id": NAME, "page_name": "workspace"})
                assert page.json()["status"] == "ok", page.json().get("message")
                path = page.json()["data"]["content_path"]
                entry = await client.get(path)
                assert entry.status_code == 200 and "bridge-sdk.js" in entry.text
                for file in ("workspace.css", "workspace.js"):
                    assert (await client.get(path + file)).status_code == 200
                boot = (await client.get(API + "/bootstrap", headers=headers)).json()
                assert {i["id"] for i in boot["instances"]} == seen
                async def body_chunks():
                    yield json.dumps({
                        "csrf": boot["csrf"], "platform_id": boot["instances"][0]["id"],
                        "stamp": boot["instances"][0]["stamp"], "scene": "group",
                    }).encode()

                streamed = await client.post(API + "/load", headers=headers, content=body_chunks())
                assert streamed.status_code == 200
                sessions = {}
                for item in boot["instances"]:
                    name = item["id"]
                    session = {"csrf": boot["csrf"], "stamp": item["stamp"], "platform_id": name, "scene": "group"}
                    sessions[name] = session
                    await exercise_editor(client, headers, session, name, path)
                assert not any(method != "GET" for method, path in calls if path.startswith("/v2/panels"))
                plugin = lifecycle.star_context.get_registered_star(NAME).star_cls
                workspace = plugin.workspace
                attempts = {}
                for name, session in sessions.items():
                    scope = (await client.post(API + "/load", headers=headers, json=session)).json()["scope"]
                    assert scope["state"] == "reserved" and scope["can_publish"] is False
                    await publish_gates(client, headers, session, scope, 2, lifecycle)
                created = editor_api(client, headers, sessions["ws"])
                synced = await created("publish", **publish_body((await created("load"))["scope"], 2))
                assert synced["state"] == "synced" and synced["has_panel"] and synced["operation_id"] is None
                assert calls.count(("POST", "/v2/panels")) == 1
                hook = editor_api(client, headers, sessions["hook"])
                if os.environ.get("PANEL_BROWSER"):
                    from browser import exercise_browser

                    await exercise_browser(client, headers, path, None, "publish", fail_publish=True)
                    unknown = (await hook("load"))["scope"]
                else:
                    unknown = await hook("publish", **publish_body((await hook("load"))["scope"], 2))
                assert unknown["state"] == "unknown" and calls.count(("POST", "/v2/panels")) == 2
                attempts["hook"] = unknown["operation_id"]
                del workspace, plugin
                assert (Path("/work/data/plugin_data") / NAME / "panels.sqlite3").is_file()
                assert (await lifecycle.plugin_manager.reload(NAME))[0]
                session = sessions["hook"]
                stale = await client.post(API + "/load", headers=headers, json=session)
                assert stale.status_code == 403
                after = (await client.get(API + "/bootstrap", headers=headers)).json()
                session["csrf"] = after["csrf"]
                loaded = await client.post(API + "/load", headers=headers, json=session)
                assert loaded.json()["revision"] == 2
                workspace = lifecycle.star_context.get_registered_star(NAME).star_cls.workspace
                for item in after["instances"]:
                    await check_receipt(client, headers, item, after["csrf"], attempts.get(item["id"]), panels, workspace)
                assert calls.count(("POST", "/v2/panels")) == 2
                hook_ref = next(item for item in after["instances"] if item["id"] == "hook")
                hook_body = dict(session, platform_id="hook", stamp=hook_ref["stamp"])
                for appid, revision in (("fixture-hook", 2), ("other-app", 0)):
                    configs[1]["appid"] = appid
                    await lifecycle.platform_manager.reload(configs[1])
                    hook = lifecycle.star_context.get_platform_inst("hook")
                    await asyncio.wait_for(hook.ready.wait(), 5)
                    stale = await client.post(API + "/load", headers=headers, json=hook_body)
                    assert stale.status_code == 409
                    boot = (await client.get(API + "/bootstrap", headers=headers)).json()
                    ref = next(item for item in boot["instances"] if item["id"] == "hook")
                    hook_body.update(stamp=ref["stamp"], csrf=boot["csrf"])
                    loaded = await client.post(API + "/load", headers=headers, json=hook_body)
                    assert loaded.json()["revision"] == revision
                    assert loaded.json()["scope"]["state"] == ("unknown" if revision else "free")
                    if not revision:
                        assert loaded.json()["draft"]["selection"]["selected"] == []
                for enabled in (False, True):
                    changed = await client.put("/api/v1/plugins/config", headers=headers,
                                               json={"plugin_id": NAME, "config": {"enabled": enabled}})
                    assert changed.status_code == 200
                    response = await client.get(API + "/bootstrap", headers=headers)
                    assert response.status_code == (200 if enabled else 403)
                await lifecycle.plugin_manager.turn_off_plugin(NAME)
                assert not any(route[0].startswith(f"/{NAME}/") for route in lifecycle.star_context.registered_web_apis)
                print("Host", astrbot.__version__, "cold start, WS + signed webhook, export, import, save, publish, reload, disable passed")
                print("Fixture: 2 creates and 1 update through POST /publish; gates, drift, version and unknown verified without replay")
        finally:
            await lifecycle.stop()
            remaining = set(asyncio.all_tasks()) - original
            for task in remaining:
                task.cancel()
            await asyncio.gather(*remaining, return_exceptions=True)
            session = getattr(html_renderer.network_strategy, "session", None)
            if session and not session.closed:
                await session.close()
        assert calls.count(("POST", "/v2/panels")) == 2
        assert calls.count(("PUT", "/v2/panels/0001")) == 1
        assert calls.count(("GET", "/v2/panels/0001")) == 6
        assert set(calls) == {
            ("POST", "/app/getAppAccessToken"),
            ("GET", "/gateway/bot"), ("GET", "/gateway-session"),
            ("GET", "/v2/groups/001-hook/info"), ("GET", "/v2/groups/001-ws/info"),
            ("GET", "/v2/panels"), ("POST", "/v2/panels"), ("GET", "/v2/panels/0001"),
            ("PUT", "/v2/panels/0001"),
        }
