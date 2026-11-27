"""Tests de GM Agent avec un faux Supervisor et un faux Home Assistant (python3 -m pytest tests/)."""
import asyncio, json, os, sys
import aiohttp
from aiohttp import web
import pytest

ADMIN, AUTRE = "jeton-admin", "jeton-non-admin"

async def faux_serveur():
    app = web.Application()
    async def core_info(r):
        assert r.headers["Authorization"] == "Bearer jeton-supervisor"
        return web.json_response({"result": "ok", "data": {"port": 80}})
    async def entrees(r):  # route réservée aux administrateurs de Home Assistant
        return web.json_response([]) if r.headers.get("Authorization") == f"Bearer {ADMIN}" else web.Response(status=401)
    async def reseau(r):
        assert r.headers["Authorization"] == "Bearer jeton-supervisor"
        return web.json_response({"result": "ok", "data": {"methode": r.method, "corps": (await r.text()) or None}})
    async def api_core(r):
        return web.json_response({"message": "API running.", "chemin": r.match_info["c"]})
    async def websocket(r):
        ws = web.WebSocketResponse(); await ws.prepare(r)
        await ws.send_json({"type": "auth_required"})
        m = await ws.receive_json()
        attendu = "jeton-supervisor" if r.path.startswith("/core") else ADMIN
        await ws.send_json({"type": "auth_ok" if m.get("access_token") == attendu else "auth_invalid"})
        cmd = await ws.receive_json()
        await ws.send_json({"id": cmd["id"], "type": "event", "event": {}})
        await ws.send_json({"id": cmd["id"], "type": "result", "success": cmd["type"] != "echec", "result": {"recu": cmd["type"]}})
        await ws.close(); return ws
    app.router.add_get("/core/info", core_info)
    app.router.add_get("/api/config/config_entries/entry", entrees)
    app.router.add_route("*", "/network/{x:.*}", reseau)
    app.router.add_get("/core/api/{c:.*}", api_core)
    app.router.add_get("/core/websocket", websocket)
    app.router.add_get("/api/websocket", websocket)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0); await site.start()
    return runner, site._server.sockets[0].getsockname()[1]

@pytest.fixture
async def client(aiohttp_client):
    runner, port = await faux_serveur()
    os.environ.update(GM_AGENT_SUPERVISOR_URL=f"http://127.0.0.1:{port}", GM_AGENT_CORE_URL=f"http://127.0.0.1:{port}", SUPERVISOR_TOKEN="jeton-supervisor")
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gm_agent"))
    import importlib, agent; importlib.reload(agent)
    c = await aiohttp_client(agent.application())
    yield c
    await runner.cleanup()

async def test_refus_sans_jeton_ou_non_admin(client):
    assert (await client.get("/sante")).status == 401
    assert (await client.get("/sante", headers={"Authorization": f"Bearer {AUTRE}"})).status == 401

async def test_sante_et_relais(client):
    h = {"Authorization": f"Bearer {ADMIN}"}
    assert (await (await client.get("/sante", headers=h)).json())["ok"] is True
    r = await client.post("/supervisor/network/interface/wlp2s0/update", headers=h, json={"ipv4": {"method": "auto"}})
    d = await r.json(); assert r.status == 200 and d["data"]["methode"] == "POST" and "wlp2s0" not in d["data"]["corps"] and "auto" in d["data"]["corps"]
    r = await client.get("/core/states", headers=h); assert (await r.json())["chemin"] == "states"

async def test_websocket(client):
    h = {"Authorization": f"Bearer {ADMIN}"}
    r = await client.post("/ws", headers=h, json={"type": "config/area_registry/list"})
    assert r.status == 200 and (await r.json())["result"] == {"recu": "config/area_registry/list"}
    assert (await client.post("/ws", headers=h, json={"type": "echec"})).status == 400
    assert (await client.post("/ws", headers=h, json={"pas": "de type"})).status == 400

async def test_websocket_identite_supervisor(client):
    h = {"Authorization": f"Bearer {ADMIN}", "X-GM-Agent-As": "supervisor"}
    r = await client.post("/ws", headers=h, json={"type": "backup/config/info"})
    assert r.status == 200
