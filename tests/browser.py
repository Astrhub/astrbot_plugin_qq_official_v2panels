"""Serve the real Dashboard responses inside a local PluginViewFrame test parent."""

import asyncio
import json
from urllib.parse import urlsplit

from aiohttp import web


async def exercise_browser(client, headers, path, snapshot, phase="gate", *, fail_publish=False):
    """Drive one Chromium phase; fail_publish rejects the first publish before it reaches the Dashboard."""
    refused = fail_publish

    async def proxy(request):
        nonlocal refused
        if request.path == "/":
            return web.FileResponse("/tests/frame.html")
        if request.path == "/view":
            raise web.HTTPFound(path)
        if refused and request.path.startswith("/api/v1/plugins/extensions/") and request.path.endswith("/publish"):
            refused = False
            return web.json_response({"status": "error", "code": "conflict", "message": "草稿或预留已变更，请刷新。"},
                                     status=409, headers={"Cache-Control": "no-store"})
        target = request.raw_path
        auth = headers if request.path.startswith("/api/v1/plugins/extensions/") else {}
        response = await client.request(request.method, target, headers=auth, content=await request.read())
        kept = {key: value for key, value in response.headers.items() if key.lower() not in (
            "content-encoding", "content-length", "transfer-encoding", "set-cookie"
        )}
        return web.Response(body=response.content, headers=kept, status=response.status_code)

    assert not urlsplit(path).netloc
    app = web.Application(client_max_size=3 * 1024**2)
    app.router.add_route("*", "/{path:.*}", proxy)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        process = await asyncio.create_subprocess_exec(
            "/opt/node", "/tests/workspace.cjs", base, phase, stdin=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(json.dumps(snapshot).encode()), 60)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode == 0, "Chromium %s phase failed: %s" % (phase, stderr.decode().strip())
    finally:
        await runner.cleanup()
