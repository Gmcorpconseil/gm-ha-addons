"""GM Agent — extension Home Assistant de GM Home.

Donne à GM Home, à Hector et à Claude un accès contrôlé à ce que le jeton d'API REST ne permet pas :
  - le Supervisor (extensions, sauvegardes, réseau, journaux)      → /supervisor/<chemin>
  - le canal WebSocket de Home Assistant (pièces, registre des entités, tableau Énergie…) → POST /ws
    (sous l'identité de l'appelant ; en-tête « X-GM-Agent-As: supervisor » pour l'identité technique)
  - l'API REST de Home Assistant, par commodité                    → /core/<chemin>

Sécurité :
  - chaque appel doit porter « Authorization: Bearer <jeton> », un jeton longue durée d'un
    utilisateur ADMINISTRATEUR de Home Assistant ; l'agent le vérifie auprès de Home Assistant
    (résultat gardé 5 minutes). Supprimer le jeton dans Home Assistant coupe l'accès.
  - MODE SECOURS (1.2.0) : si Home Assistant ne répond pas (arrêté, bloqué), l'agent accepte un jeton
    déjà validé dans les 30 derniers jours (seule son empreinte SHA-256 est gardée, dans /data), et
    SEULEMENT pour les gestes de secours : état et journaux, relancer Home Assistant, redémarrer
    l'ordinateur, relancer le DNS (liste SECOURS). Un jeton refusé par Home Assistant est oublié.
  - l'agent n'est exposé que par le tunnel Cloudflare (et le port 8099 du réseau local) ;
  - chaque appel est noté dans le journal de l'extension (méthode, chemin, statut ; jamais les jetons).
Aucun secret n'est stocké dans le code ni sur le disque.
"""

import asyncio
import hashlib
import json
import logging
import os
import time

import aiohttp
from aiohttp import web

VERSION = "1.2.0"
PORT = 8099
SUPERVISOR = os.environ.get("GM_AGENT_SUPERVISOR_URL", "http://supervisor")  # modifiable pour les tests
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
CACHE_SECONDES = 300
DELAI_WS = 60
DONNEES = os.environ.get("GM_AGENT_DATA", "/data")
SECOURS_JOURS = 30
# Gestes permis quand Home Assistant ne répond pas (méthode, chemin sous /supervisor/)
SECOURS = {
    ("GET", "core/info"), ("GET", "core/logs"), ("GET", "core/stats"), ("POST", "core/start"), ("POST", "core/restart"),
    ("POST", "core/stop"), ("GET", "host/info"), ("GET", "host/logs"), ("POST", "host/reboot"), ("GET", "network/info"),
    ("GET", "dns/info"), ("POST", "dns/restart"), ("GET", "info"), ("GET", "supervisor/info"), ("GET", "supervisor/logs"),
    ("GET", "resolution/info"),
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gm_agent")

_cache_jetons: dict[str, float] = {}
_url_core: str | None = None


def _empreinte(jeton: str) -> str:
    return hashlib.sha256(jeton.encode()).hexdigest()


def _entetes_supervisor() -> dict:
    return {"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}


async def url_core(session: aiohttp.ClientSession) -> str:
    """Adresse directe de Home Assistant (réseau de l'hôte), pour vérifier les jetons des appelants."""
    global _url_core
    if _url_core:
        return _url_core
    port = 8123
    try:
        async with session.get(f"{SUPERVISOR}/core/info", headers=_entetes_supervisor()) as r:
            infos = (await r.json()).get("data", {})
            port = int(infos.get("port") or 8123)
    except Exception as err:  # noqa: BLE001
        log.warning("port de Home Assistant inconnu (%s), 8123 par défaut", err)
    _url_core = os.environ.get("GM_AGENT_CORE_URL") or f"http://homeassistant:{port}"
    return _url_core


def _fichier_secours() -> str:
    return os.path.join(DONNEES, "jetons_valides.json")


def _lire_secours() -> dict:
    try:
        with open(_fichier_secours(), encoding="utf-8") as f:
            return {k: v for k, v in json.load(f).items() if v > time.time()}
    except (OSError, ValueError):
        return {}


def _ecrire_secours(empreintes: dict) -> None:
    try:
        os.makedirs(DONNEES, exist_ok=True)
        tmp = _fichier_secours() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(empreintes, f)
        os.replace(tmp, _fichier_secours())
    except OSError as err:
        log.warning("empreintes de secours non enregistrées : %s", err)


async def jeton_admin_valide(session: aiohttp.ClientSession, jeton: str) -> bool | None:
    """True : jeton accepté par Home Assistant (route réservée aux administrateurs) ; False : refusé ;
    None : Home Assistant ne répond pas (erreur réseau ou 5xx) — le mode secours décide."""
    cle = _empreinte(jeton)
    if _cache_jetons.get(cle, 0) > time.time():
        return True
    try:
        async with session.get(
            f"{await url_core(session)}/api/config/config_entries/entry",
            headers={"Authorization": f"Bearer {jeton}"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as r:
            statut = r.status
    except Exception as err:  # noqa: BLE001
        log.warning("Home Assistant ne répond pas : %s", err)
        return None
    if statut >= 500:
        return None
    secours = _lire_secours()
    if statut == 200:
        _cache_jetons[cle] = time.time() + CACHE_SECONDES
        if secours.get(cle, 0) < time.time() + (SECOURS_JOURS - 1) * 86400:   # au plus une écriture par jour
            secours[cle] = time.time() + SECOURS_JOURS * 86400
            _ecrire_secours(secours)
        return True
    if cle in secours:   # refusé par Home Assistant : oublié aussi pour le mode secours
        del secours[cle]
        _ecrire_secours(secours)
    return False


def geste_de_secours(methode: str, chemin: str) -> bool:
    if chemin == "/sante":
        return True
    if not chemin.startswith("/supervisor/"):
        return False
    return (methode, chemin[len("/supervisor/"):].rstrip("/")) in SECOURS


@web.middleware
async def authentification(request: web.Request, handler):
    entete = request.headers.get("Authorization", "")
    jeton = entete[7:].strip() if entete.startswith("Bearer ") else ""
    valide = await jeton_admin_valide(request.app["session"], jeton) if jeton else False
    if valide is None:
        if _empreinte(jeton) in _lire_secours() and geste_de_secours(request.method, request.path):
            reponse = await handler(request)
            log.warning("SECOURS %s %s -> %s (Home Assistant ne répond pas)", request.method, request.path, reponse.status)
            return reponse
        log.info("%s %s -> 503 (Home Assistant ne répond pas)", request.method, request.path)
        return web.json_response({"erreur": "Home Assistant ne répond pas ; seuls les gestes de secours sont possibles",
                                  "secours": sorted(f"{m} /supervisor/{c}" for m, c in SECOURS)}, status=503)
    if not valide:
        log.info("%s %s -> 401", request.method, request.path)
        return web.json_response({"erreur": "jeton administrateur Home Assistant requis"}, status=401)
    reponse = await handler(request)
    log.info("%s %s -> %s", request.method, request.path, reponse.status)
    return reponse


async def sante(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "agent": "gm_agent", "version": VERSION})


async def relais(request: web.Request, base: str) -> web.Response:
    """Relaie la requête telle quelle (méthode, paramètres, corps) avec le jeton du Supervisor."""
    session: aiohttp.ClientSession = request.app["session"]
    corps = await request.read()
    entetes = _entetes_supervisor()
    if request.content_type:
        entetes["Content-Type"] = request.content_type
    url = f"{base}/{request.match_info['chemin']}"
    async with session.request(
        request.method, url, params=request.query, data=corps or None, headers=entetes,
        timeout=aiohttp.ClientTimeout(total=600),
    ) as r:
        contenu = await r.read()
        return web.Response(status=r.status, body=contenu,
                            content_type=r.content_type or "application/octet-stream")


async def supervisor(request: web.Request) -> web.Response:
    return await relais(request, SUPERVISOR)


async def core(request: web.Request) -> web.Response:
    return await relais(request, f"{SUPERVISOR}/core/api")


async def commande_ws(session: aiohttp.ClientSession, message: dict, jeton: str | None = None) -> dict:
    """Envoie UNE commande WebSocket à Home Assistant et renvoie sa réponse (type « result »).

    Par défaut, sous l'identité de l'appelant (son jeton) : les réglages propres à l'utilisateur
    (avertissement de la boutique Marketplace…) s'appliquent et les actions sont tracées à son nom.
    Sans jeton : identité technique du Supervisor."""
    if jeton:
        url = (await url_core(session)).replace("http", "ws", 1) + "/api/websocket"
    else:
        url = f"{SUPERVISOR}/core/websocket"
    async with session.ws_connect(url, timeout=DELAI_WS) as ws:
        accueil = await ws.receive_json(timeout=DELAI_WS)
        if accueil.get("type") != "auth_required":
            raise RuntimeError(f"réponse inattendue : {accueil}")
        await ws.send_json({"type": "auth", "access_token": jeton or SUPERVISOR_TOKEN})
        auth = await ws.receive_json(timeout=DELAI_WS)
        if auth.get("type") != "auth_ok":
            raise RuntimeError(f"authentification WebSocket refusée : {auth.get('type')}")
        await ws.send_json({**message, "id": 1})
        while True:
            reponse = await ws.receive_json(timeout=DELAI_WS)
            if reponse.get("id") == 1 and reponse.get("type") == "result":
                return reponse


async def ws(request: web.Request) -> web.Response:
    try:
        message = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"erreur": "corps JSON attendu"}, status=400)
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        return web.json_response({"erreur": "champ « type » attendu"}, status=400)
    message.pop("id", None)
    try:
        entete = request.headers.get("Authorization", "")
        comme_supervisor = request.headers.get("X-GM-Agent-As", "").lower() == "supervisor"
        jeton = None if comme_supervisor else entete[7:].strip()
        reponse = await commande_ws(request.app["session"], message, jeton)
    except asyncio.TimeoutError:
        return web.json_response({"erreur": "délai dépassé"}, status=504)
    except Exception as err:  # noqa: BLE001
        return web.json_response({"erreur": str(err)}, status=502)
    return web.json_response(reponse, status=200 if reponse.get("success") else 400)


async def demarrage(app: web.Application) -> None:
    app["session"] = aiohttp.ClientSession()


async def arret(app: web.Application) -> None:
    await app["session"].close()


def application() -> web.Application:
    app = web.Application(middlewares=[authentification], client_max_size=50 * 1024 * 1024)
    app.on_startup.append(demarrage)
    app.on_cleanup.append(arret)
    app.router.add_get("/sante", sante)
    app.router.add_post("/ws", ws)
    app.router.add_route("*", "/supervisor/{chemin:.*}", supervisor)
    app.router.add_route("*", "/core/{chemin:.*}", core)
    return app


if __name__ == "__main__":
    if not SUPERVISOR_TOKEN:
        log.error("SUPERVISOR_TOKEN absent : l'agent doit tourner comme extension Home Assistant")
    log.info("GM Agent %s à l'écoute sur le port %s", VERSION, PORT)
    web.run_app(application(), port=PORT, access_log=None)
