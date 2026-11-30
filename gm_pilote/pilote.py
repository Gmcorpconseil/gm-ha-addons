"""GM Pilote — agents de pilotage de GM Home, dans Home Assistant (24 h / 24, sur le Toshiba).

Boucle : toutes les 10 s, lit les décisions de Grégory (`input_text.gm_pilote_decision`, écrit par GM Home :
« accepter:<id> », « refuser:<id> », « annuler:<id> ») ; tous les `intervalle_secondes`, fait tourner chaque
stratégie (strategies.py), exécute (Automatique) ou propose (Me proposer), journalise, puis publie son état dans
l'entité `sensor.gm_pilote` (propositions en cours, journal récent, état de chaque stratégie) que GM Home affiche.

Garde-fous communs : une action ne vise qu'une entité ; seuls les services listés dans SERVICES_AUTORISES sont
appelés ; la serrure, l'alarme et les thermostats de secours ne sont jamais touchés ; tout est noté au journal
(/data/journal.jsonl, et carnet de bord de Home Assistant) et annulable.
"""
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from strategies import DUREE_PROPOSITION, MODES, STRATEGIES

VERSION = "0.1.0"
DONNEES = Path(os.environ.get("GM_PILOTE_DATA", "/data"))
FUSEAU = ZoneInfo("Europe/Paris")
ENTITE_ETAT = "sensor.gm_pilote"
ENTITE_DECISION = "input_text.gm_pilote_decision"
SERVICES_AUTORISES = {"switch.turn_on", "switch.turn_off"}
INTERDITS = ("lock.", "alarm_control_panel.", "climate.thermostat_")  # serrure, alarme, thermostats Moes de secours
JOURNAL_PUBLIE = 30

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gm_pilote")


def _nombre(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class HomeAssistant:
    """Accès à l'API REST de Home Assistant par le Supervisor (jeton de l'extension, jamais stocké)."""

    def __init__(self, session, url="http://supervisor/core/api", jeton=None):
        self.session, self.url = session, url
        self.entetes = {"Authorization": f"Bearer {jeton or os.environ.get('SUPERVISOR_TOKEN', '')}"}

    async def etats(self) -> dict:
        async with self.session.get(f"{self.url}/states", headers=self.entetes) as r:
            r.raise_for_status()
            return {e["entity_id"]: e for e in await r.json()}

    async def appeler(self, service: str, donnees: dict):
        domaine, nom = service.split(".", 1)
        async with self.session.post(f"{self.url}/services/{domaine}/{nom}", headers=self.entetes, json=donnees) as r:
            r.raise_for_status()

    async def publier(self, entite: str, etat: str, attributs: dict):
        async with self.session.post(f"{self.url}/states/{entite}", headers=self.entetes,
                                     json={"state": etat, "attributes": attributs}) as r:
            r.raise_for_status()


class Pilote:
    def __init__(self, ha, options: dict, dossier: Path = DONNEES):
        self.ha, self.opt, self.dossier = ha, options, dossier
        self.fichier_memoire = dossier / "memoire.json"
        self.fichier_journal = dossier / "journal.jsonl"
        try:
            self.mem = json.loads(self.fichier_memoire.read_text())
        except (OSError, ValueError):
            self.mem = {}
        self.mem.setdefault("strategies", {})
        self.mem.setdefault("propositions", [])
        self.mem.setdefault("compteur", 0)
        self.etats = {}
        self.dernier_tour = None
        self.erreur = None

    # ---------- utilitaires ----------
    def _etat(self, entite):
        return (self.etats.get(entite) or {}).get("state")

    def _nouvel_id(self, maintenant):
        self.mem["compteur"] += 1
        return f"p_{maintenant:%Y%m%d_%H%M%S}_{self.mem['compteur']}"

    def journal(self, maintenant=None, limite=JOURNAL_PUBLIE) -> list:
        try:
            lignes = self.fichier_journal.read_text().splitlines()[-limite:]
        except OSError:
            return []
        return [json.loads(x) for x in reversed(lignes) if x.strip()]

    async def noter(self, maintenant, strategie, texte, **plus):
        ligne = {"id": self._nouvel_id(maintenant), "le": maintenant.isoformat(timespec="seconds"),
                 "app": "home", "origine": "automatique", "strategie": strategie, "texte": texte, **plus}
        self.dossier.mkdir(parents=True, exist_ok=True)
        with self.fichier_journal.open("a") as f:
            f.write(json.dumps(ligne, ensure_ascii=False) + "\n")
        log.info("%s : %s", strategie, texte)
        try:
            await self.ha.appeler("logbook.log", {"name": "GM Pilote", "message": texte,
                                                  **({"entity_id": plus["entite"]} if plus.get("entite") else {})})
        except Exception as err:  # noqa: BLE001 — le carnet de bord est un plus, pas une condition
            log.warning("carnet de bord indisponible : %s", err)
        return ligne

    def sauver(self):
        self.dossier.mkdir(parents=True, exist_ok=True)
        tmp = self.fichier_memoire.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.mem, ensure_ascii=False))
        tmp.replace(self.fichier_memoire)

    async def executer(self, maintenant, decision, origine="automatique", proposition=None):
        service, entite = decision["service"], decision["entite"]
        if service not in SERVICES_AUTORISES or entite.startswith(INTERDITS) or service.split(".")[0] != entite.split(".")[0]:
            await self.noter(maintenant, decision["strategie"], f"Action refusée par les garde-fous : {service} {entite}")
            return None
        await self.ha.appeler(service, {"entity_id": entite})
        self._apres_service(service, entite)
        strat = self._strategie(decision["strategie"])
        strat.executee(decision, self.mem["strategies"].setdefault(strat.id, {}), maintenant)
        return await self.noter(maintenant, decision["strategie"], decision["texte"], origine=origine,
                                service=service, entite=entite, inverse=decision.get("inverse"),
                                cle=decision.get("cle"), proposition=proposition)

    def _apres_service(self, service, entite):
        """L'état lu en début de cycle est périmé après une action : on le corrige localement."""
        if service.endswith((".turn_on", ".turn_off")):
            self.etats.setdefault(entite, {})["state"] = "on" if service.endswith("_on") else "off"

    def _strategie(self, ident):
        return next(s for s in STRATEGIES if s.id == ident)

    # ---------- décisions de Grégory (GM Home) ----------
    async def lire_decision(self, maintenant):
        brut = (self._etat(ENTITE_DECISION) or "").strip()
        if not brut or ":" not in brut or brut in ("unknown", "unavailable"):
            return
        verbe, ident = brut.split(":", 1)
        await self.ha.appeler("input_text.set_value", {"entity_id": ENTITE_DECISION, "value": ""})
        self.etats.setdefault(ENTITE_DECISION, {})["state"] = ""
        props = self.mem["propositions"]
        prop = next((p for p in props if p["id"] == ident), None)
        if verbe in ("accepter", "refuser") and prop:
            props.remove(prop)
            strat = self._strategie(prop["strategie"])
            if verbe == "accepter":
                await self.executer(maintenant, prop, origine="utilisateur", proposition=prop["id"])
            else:
                strat.refusee(prop["cle"], self.mem["strategies"].setdefault(strat.id, {}), maintenant)
                await self.noter(maintenant, prop["strategie"], f"Proposition refusée : {prop['texte']}", origine="utilisateur")
            await self._notifier_retrait(prop)
        elif verbe == "annuler":
            ligne = next((x for x in self.journal(limite=200) if x["id"] == ident), None)
            deja = any(x.get("annule") == ident for x in self.journal(limite=200))
            if not ligne or ligne.get("inverse") not in SERVICES_AUTORISES or deja:
                return
            await self.ha.appeler(ligne["inverse"], {"entity_id": ligne["entite"]})
            self._apres_service(ligne["inverse"], ligne["entite"])
            strat = self._strategie(ligne["strategie"])
            strat.annulee(ligne, self.mem["strategies"].setdefault(strat.id, {}), maintenant)
            await self.noter(maintenant, ligne["strategie"], f"Annulé : {ligne['texte']}", origine="utilisateur",
                             service=ligne["inverse"], entite=ligne["entite"], annule=ligne["id"])
        else:
            log.info("décision ignorée (inconnue ou périmée) : %s", brut)

    async def _notifier_retrait(self, prop):
        try:
            await self.ha.appeler("persistent_notification.dismiss", {"notification_id": prop["id"]})
        except Exception:  # noqa: BLE001
            pass

    # ---------- tour des stratégies ----------
    def observations(self):
        o = self.opt
        return {
            "entite": o["chauffe_eau_interrupteur"],
            "chauffe_eau_on": self._etat(o["chauffe_eau_interrupteur"]) == "on",
            "chauffe_eau_puissance": _nombre(self._etat(o["chauffe_eau_puissance"])),
            "puissance_reseau": _nombre(self._etat(o["puissance_reseau"])),
            "heures_creuses": self._etat(o["heures_creuses"]) == "on",
            "tempo": self._etat(o["couleur_tempo"]),
            "delestage_en_cours": bool((self._etat("input_text.delestage_en_cours") or "").strip(" ,")),
            "jour_rouge_actif": self._etat("input_boolean.delestage_jour_rouge_actif") == "on",
        }

    def reglages(self, strat):
        mode = self._etat(strat.mode_entite)
        reg = {"mode": mode if mode in MODES else "Désactivé"}  # entité absente → rien ne se passe
        for cle, (entite, defaut) in strat.reglages.items():
            v = _nombre(self._etat(entite))
            reg[cle] = defaut if v is None else v
        return reg

    async def tour(self, maintenant):
        obs = self.observations()
        if obs["puissance_reseau"] is None or self._etat(obs["entite"]) in (None, "unavailable", "unknown"):
            self.erreur = "mesures indisponibles (compteur ou chauffe-eau)"
            return
        self.erreur = None
        props = self.mem["propositions"]
        for p in [p for p in props if datetime.fromisoformat(p["expire"]) <= maintenant]:
            props.remove(p)
            await self._notifier_retrait(p)
        for strat in STRATEGIES:
            mem = self.mem["strategies"].setdefault(strat.id, {})
            for d in strat.decider(obs, mem, self.reglages(strat), maintenant):
                existante = next((p for p in props if p["strategie"] == strat.id and p.get("cle") == d.get("cle")), None)
                if d["type"] == "agir":
                    if existante:
                        props.remove(existante)
                    await self.executer(maintenant, d)
                elif d["type"] == "proposer" and not existante:
                    p = {**d, "id": self._nouvel_id(maintenant), "cree": maintenant.isoformat(timespec="seconds"),
                         "expire": (maintenant + DUREE_PROPOSITION).isoformat(timespec="seconds")}
                    props.append(p)
                    await self.noter(maintenant, strat.id, f"Proposé : {d['texte']}", proposition=p["id"])
                    try:
                        await self.ha.appeler("persistent_notification.create", {
                            "notification_id": p["id"], "title": f"GM Pilote : {strat.nom}",
                            "message": f"{d['texte']}. À valider dans GM Home (valable 15 min)."})
                    except Exception:  # noqa: BLE001
                        pass
                elif d["type"] == "retirer" and existante:
                    props.remove(existante)
                    await self._notifier_retrait(existante)
                elif d["type"] == "noter":
                    await self.noter(maintenant, strat.id, d["texte"])
        self.dernier_tour = maintenant

    async def publier(self, maintenant):
        strategies = {}
        for s in STRATEGIES:
            m = self.mem["strategies"].get(s.id, {})
            strategies[s.id] = {"nom": s.nom, "mode": self.reglages(s)["mode"], "en_cours": bool(m.get("solaire")),
                                "demarrages_du_jour": m.get("demarrages", 0), "eau_chaude_le": m.get("chaud_le")}
        await self.ha.publier(ENTITE_ETAT, "erreur" if self.erreur else "ok", {
            "friendly_name": "GM Pilote", "icon": "mdi:robot", "version": VERSION, "erreur": self.erreur,
            "dernier_tour": self.dernier_tour.isoformat(timespec="seconds") if self.dernier_tour else None,
            "strategies": strategies,
            "propositions": [{k: p[k] for k in ("id", "strategie", "texte", "cree", "expire")} for p in self.mem["propositions"]],
            "journal": [{k: x.get(k) for k in ("id", "le", "strategie", "texte", "origine", "inverse", "annule")}
                        for x in self.journal()],
        })

    async def cycle(self, maintenant, avec_strategies=True):
        self.etats = await self.ha.etats()
        await self.lire_decision(maintenant)
        if avec_strategies:
            await self.tour(maintenant)
        self.sauver()
        await self.publier(maintenant)


async def principal():
    import aiohttp
    try:
        options = json.loads((DONNEES / "options.json").read_text())
    except (OSError, ValueError):
        options = {}
    defauts = {"intervalle_secondes": 30, "chauffe_eau_interrupteur": "switch.chauffe_eau_interrupteur_1",
               "chauffe_eau_puissance": "sensor.chauffe_eau_puissance",
               "puissance_reseau": "sensor.compteur_maison_puissance_totale",
               "heures_creuses": "binary_sensor.maison_rte_tempo_heures_creuses",
               "couleur_tempo": "sensor.maison_rte_tempo_couleur_actuelle"}
    options = {**defauts, **options}
    log.info("GM Pilote %s démarré", VERSION)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        pilote = Pilote(HomeAssistant(session), options)
        prochain = datetime.now(FUSEAU)
        while True:
            maintenant = datetime.now(FUSEAU)
            avec = maintenant >= prochain
            if avec:
                prochain = maintenant + timedelta(seconds=int(options["intervalle_secondes"]))
            try:
                await pilote.cycle(maintenant, avec)
            except Exception as err:  # noqa: BLE001 — l'agent ne doit jamais s'arrêter
                log.exception("tour en échec : %s", err)
            await asyncio.sleep(10)


if __name__ == "__main__":
    asyncio.run(principal())
