"""GM Pilote — moteur de routines de GM Home, dans Home Assistant (24 h / 24, sur le Toshiba).

Boucle : toutes les 10 s, lit les décisions de Grégory (`input_text.gm_pilote_decision`, écrit par GM Home :
« accepter:<id> », « refuser:<id> », « annuler:<id> ») ; tous les `intervalle_secondes`, fait tourner chaque routine
(routines.py), arbitre (un seul pilote par appareil, le plus prioritaire), exécute (Automatique) ou propose
(Me proposer), journalise, puis publie son état dans `sensor.gm_pilote` (routines, propositions, journal récent,
chocs possibles entre routines) que GM Home affiche.

Garde-fous communs : chaque étape ne vise qu'une entité, avec un service de son domaine pris dans SERVICES_AUTORISES,
parmi les appareils déclarés par la routine ; la serrure, l'alarme et les thermostats Moes de secours ne sont jamais
touchés ; tout est noté au journal (/data/journal.jsonl, et carnet de bord de Home Assistant) et annulable.
"""
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from routines import DUREE_PROPOSITION, MODES, analyser_chocs, creer_routines, programmations_observees

VERSION = "0.3.0"
DONNEES = Path(os.environ.get("GM_PILOTE_DATA", "/data"))
FUSEAU = ZoneInfo("Europe/Paris")
ENTITE_ETAT = "sensor.gm_pilote"
ENTITE_DECISION = "input_text.gm_pilote_decision"
SERVICES_AUTORISES = {"switch.turn_on", "switch.turn_off", "climate.set_temperature", "climate.set_hvac_mode", "climate.set_preset_mode"}
INTERDITS = ("lock.", "alarm_control_panel.", "climate.thermostat_")  # serrure, alarme, thermostats Moes de secours
JOURNAL_PUBLIE = 30
DEFAUTS = {
    "intervalle_secondes": 30,
    "chauffe_eau_interrupteur": "switch.chauffe_eau_interrupteur_1",
    "chauffe_eau_puissance": "sensor.chauffe_eau_puissance",
    "puissance_reseau": "sensor.compteur_maison_puissance_totale",
    "heures_creuses": "binary_sensor.maison_rte_tempo_heures_creuses",
    "couleur_tempo": "sensor.maison_rte_tempo_couleur_actuelle",
    "zones_pac": ["climate.maison_room_0_climatisation", "climate.maison_room_1_climatisation",
                  "climate.maison_room_2_climatisation", "climate.maison_room_3_climatisation"],
    "pac_absence": "switch.maison_hub_cozytouch_absence",
}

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

    async def carnet(self, debut: datetime, fin: datetime) -> list:
        async with self.session.get(f"{self.url}/logbook/{debut.isoformat()}", headers=self.entetes,
                                    params={"end_time": fin.isoformat()}) as r:
            r.raise_for_status()
            return await r.json()

    async def publier(self, entite: str, etat: str, attributs: dict):
        async with self.session.post(f"{self.url}/states/{entite}", headers=self.entetes,
                                     json={"state": etat, "attributes": attributs}) as r:
            r.raise_for_status()


class Pilote:
    def __init__(self, ha, options: dict, dossier: Path = DONNEES):
        self.ha, self.opt, self.dossier = ha, {**DEFAUTS, **options}, dossier
        self.routines = creer_routines(self.opt)
        self.fichier_memoire = dossier / "memoire.json"
        self.fichier_journal = dossier / "journal.jsonl"
        try:
            self.mem = json.loads(self.fichier_memoire.read_text())
        except (OSError, ValueError):
            self.mem = {}
        if "strategies" in self.mem and "routines" not in self.mem:  # mémoire de la 0.1.0
            self.mem["routines"] = self.mem.pop("strategies")
        for cle, defaut in (("routines", {}), ("propositions", []), ("compteur", 0), ("pilotes", {})):
            self.mem.setdefault(cle, defaut)
        self.etats, self.dernier_tour, self.erreur = {}, None, None
        self.programmations, self.programmations_le = self.mem.get("programmations", []), None

    # ---------- utilitaires ----------
    def _etat(self, entite):
        return (self.etats.get(entite) or {}).get("state")

    def _nouvel_id(self, maintenant):
        self.mem["compteur"] += 1
        return f"p_{maintenant:%Y%m%d_%H%M%S}_{self.mem['compteur']}"

    def _routine(self, ident):
        return next((r for r in self.routines if r.id == ident), None)

    def _mem(self, routine):
        return self.mem["routines"].setdefault(routine.id, {})

    def journal(self, limite=JOURNAL_PUBLIE) -> list:
        try:
            lignes = self.fichier_journal.read_text().splitlines()[-limite:]
        except OSError:
            return []
        return [json.loads(x) for x in reversed(lignes) if x.strip()]

    async def noter(self, maintenant, routine, texte, **plus):
        ligne = {"id": self._nouvel_id(maintenant), "le": maintenant.isoformat(timespec="seconds"),
                 "app": "home", "origine": "automatique", "routine": routine, "texte": texte, **plus}
        self.dossier.mkdir(parents=True, exist_ok=True)
        with self.fichier_journal.open("a") as f:
            f.write(json.dumps(ligne, ensure_ascii=False) + "\n")
        log.info("%s : %s", routine, texte)
        try:
            await self.ha.appeler("logbook.log", {"name": "GM Pilote", "message": texte})
        except Exception as err:  # noqa: BLE001 — le carnet de bord est un plus, pas une condition
            log.warning("carnet de bord indisponible : %s", err)
        return ligne

    def sauver(self):
        self.dossier.mkdir(parents=True, exist_ok=True)
        tmp = self.fichier_memoire.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.mem, ensure_ascii=False))
        tmp.replace(self.fichier_memoire)

    # ---------- garde-fous et arbitrage ----------
    def controler(self, routine, etapes) -> str | None:
        """Raison du refus, ou None si toutes les étapes sont permises."""
        permis = set(routine.appareils())
        for e in etapes:
            s, ent = e["service"], e["entite"]
            if s not in SERVICES_AUTORISES or ent.startswith(INTERDITS) or s.split(".")[0] != ent.split(".")[0] or ent not in permis:
                return f"{s} sur {ent} non permis"
        return None

    def pilote_prioritaire(self, routine, etapes):
        """Routine plus prioritaire qui pilote déjà un des appareils, ou None."""
        for e in etapes:
            autre = self._routine(self.mem["pilotes"].get(e["entite"], ""))
            if autre and autre.id != routine.id and autre.priorite < routine.priorite:
                return autre
        return None

    def _apres_service(self, service, entite, donnees):
        """L'état lu en début de cycle est périmé après une action : on le corrige localement."""
        s = self.etats.setdefault(entite, {})
        if service.endswith((".turn_on", ".turn_off")):
            s["state"] = "on" if service.endswith("_on") else "off"
        elif service == "climate.set_hvac_mode":
            s["state"] = donnees.get("hvac_mode")
        elif service in ("climate.set_temperature", "climate.set_preset_mode"):
            s.setdefault("attributes", {}).update(donnees)

    async def executer(self, maintenant, d, origine="automatique", proposition=None):
        routine = self._routine(d["routine"])
        etapes = d.get("etapes") or []
        refus = self.controler(routine, etapes) or self.controler(routine, d.get("inverse") or [])
        if refus:
            await self.noter(maintenant, routine.id, f"Action refusée par les garde-fous : {refus}")
            return None
        autre = self.pilote_prioritaire(routine, etapes)
        if autre:
            await self.noter(maintenant, routine.id, f"Écarté : « {autre.nom} » pilote déjà cet appareil et passe avant")
            return None
        for e in etapes:
            donnees = e.get("donnees") or {}
            await self.ha.appeler(e["service"], {"entity_id": e["entite"], **donnees})
            self._apres_service(e["service"], e["entite"], donnees)
        self._pilotes(routine, d)
        routine.executee(d, self._mem(routine), maintenant)
        return await self.noter(maintenant, routine.id, d["texte"], origine=origine, etapes=etapes,
                                inverse=d.get("inverse"), cle=d.get("cle"), proposition=proposition)

    def _pilotes(self, routine, d):
        for ent in d.get("prendre") or []:
            self.mem["pilotes"][ent] = routine.id
        for ent in d.get("liberer") or []:
            if self.mem["pilotes"].get(ent) == routine.id:
                del self.mem["pilotes"][ent]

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
            routine = self._routine(prop["routine"])
            if verbe == "accepter":
                await self.executer(maintenant, prop, origine="utilisateur", proposition=prop["id"])
            else:
                routine.refusee(prop["cle"], self._mem(routine), maintenant)
                await self.noter(maintenant, routine.id, f"Proposition refusée : {prop['texte']}", origine="utilisateur")
            await self._notifier_retrait(prop)
        elif verbe == "annuler":
            lignes = self.journal(limite=500)
            ligne = next((x for x in lignes if x["id"] == ident), None)
            routine = self._routine((ligne or {}).get("routine") or (ligne or {}).get("strategie", ""))
            if not ligne or not routine or any(x.get("annule") == ident for x in lignes):
                return
            inverse = ligne.get("inverse") or []
            if isinstance(inverse, str):  # journal de la 0.1.0
                inverse = [{"service": inverse, "entite": ligne["entite"]}]
            if not inverse or self.controler(routine, inverse):
                return
            for e in inverse:
                donnees = e.get("donnees") or {}
                await self.ha.appeler(e["service"], {"entity_id": e["entite"], **donnees})
                self._apres_service(e["service"], e["entite"], donnees)
            self._pilotes(routine, {"liberer": [e["entite"] for e in inverse]})
            routine.annulee(ligne, self._mem(routine), maintenant)
            await self.noter(maintenant, routine.id, f"Annulé : {ligne['texte']}", origine="utilisateur", etapes=inverse, annule=ligne["id"])
        else:
            log.info("décision ignorée (inconnue ou périmée) : %s", brut)

    async def _notifier_retrait(self, prop):
        try:
            await self.ha.appeler("persistent_notification.dismiss", {"notification_id": prop["id"]})
        except Exception:  # noqa: BLE001
            pass

    # ---------- tour des routines ----------
    def observations(self):
        o = self.opt
        return {
            "etats": self.etats,
            "heures_creuses": self._etat(o["heures_creuses"]) == "on",
            "tempo": self._etat(o["couleur_tempo"]),
            "delestage_en_cours": bool((self._etat("input_text.delestage_en_cours") or "").strip(" ,")),
            "jour_rouge_actif": self._etat("input_boolean.delestage_jour_rouge_actif") == "on",
        }

    def reglages(self, routine):
        mode = self._etat(routine.mode_entite)
        reg = {"mode": mode if mode in MODES else "Désactivé"}  # réglage absent → la routine ne fait rien
        for cle, (entite, defaut) in routine.reglages.items():
            v = _nombre(self._etat(entite))
            reg[cle] = defaut if v is None else v
        return reg

    async def relever_programmations(self, maintenant):
        """Une fois par heure : programmations extérieures observées sur les 7 derniers jours."""
        if self.programmations_le and maintenant - self.programmations_le < timedelta(hours=1):
            return
        self.programmations_le = maintenant
        try:
            lignes = await self.ha.carnet(maintenant - timedelta(days=7), maintenant)
        except Exception as err:  # noqa: BLE001 — on garde le dernier relevé
            log.warning("carnet de bord illisible : %s", err)
            return
        self.programmations = self.mem["programmations"] = programmations_observees(lignes)

    async def tour(self, maintenant):
        obs = self.observations()
        self.erreur = None if _nombre(self._etat(self.opt["puissance_reseau"])) is not None else "compteur de la maison indisponible"
        props = self.mem["propositions"]
        for p in [p for p in props if datetime.fromisoformat(p["expire"]) <= maintenant]:
            props.remove(p)
            await self._notifier_retrait(p)
        for routine in sorted(self.routines, key=lambda r: r.priorite):
            mem = self._mem(routine)
            try:
                decisions = routine.decider(obs, mem, self.reglages(routine), maintenant)
            except Exception as err:  # noqa: BLE001 — une routine en panne ne bloque pas les autres
                log.exception("routine %s en échec", routine.id)
                self.erreur = f"routine {routine.nom} en échec : {err}"
                continue
            for d in decisions:
                existante = next((p for p in props if p["routine"] == routine.id and p.get("cle") == d.get("cle")), None)
                if d["type"] == "agir":
                    if existante:
                        props.remove(existante)
                        await self._notifier_retrait(existante)
                    await self.executer(maintenant, d)
                elif d["type"] == "proposer" and not existante:
                    if self.controler(routine, d["etapes"]) or self.pilote_prioritaire(routine, d["etapes"]):
                        continue
                    p = {**d, "id": self._nouvel_id(maintenant), "cree": maintenant.isoformat(timespec="seconds"),
                         "expire": (maintenant + DUREE_PROPOSITION).isoformat(timespec="seconds")}
                    props.append(p)
                    await self.noter(maintenant, routine.id, f"Proposé : {d['texte']}", proposition=p["id"])
                    try:
                        await self.ha.appeler("persistent_notification.create", {
                            "notification_id": p["id"], "title": f"GM Pilote : {routine.nom}",
                            "message": f"{d['texte']}. À valider dans GM Home (valable 15 min)."})
                    except Exception:  # noqa: BLE001
                        pass
                elif d["type"] == "retirer" and existante:
                    props.remove(existante)
                    await self._notifier_retrait(existante)
                elif d["type"] == "liberer":
                    self._pilotes(routine, d)
                    if d.get("cle"):
                        routine.executee(d, mem, maintenant)
                elif d["type"] == "noter":
                    await self.noter(maintenant, routine.id, d["texte"])
        self.dernier_tour = maintenant

    async def publier(self, maintenant):
        routines = {}
        for r in self.routines:
            routines[r.id] = {"nom": r.nom, "mode": self.reglages(r)["mode"], "priorite": r.priorite, "niveau": r.niveau,
                              "appareils": r.appareils(), **r.resume(self._mem(r))}
        await self.ha.publier(ENTITE_ETAT, "erreur" if self.erreur else "ok", {
            "friendly_name": "GM Pilote", "icon": "mdi:robot", "version": VERSION, "erreur": self.erreur,
            "dernier_tour": self.dernier_tour.isoformat(timespec="seconds") if self.dernier_tour else None,
            "routines": routines, "strategies": routines,  # « strategies » : nom de la 0.1.0, lu par GM Home 1.6.0
            "pilotes": self.mem["pilotes"],
            "chocs": analyser_chocs(self.routines, self.etats, self.programmations),
            "programmations": self.programmations,
            "propositions": [{k: p[k] for k in ("id", "routine", "texte", "cree", "expire")} for p in self.mem["propositions"]],
            "journal": [{"id": x.get("id"), "le": x.get("le"), "routine": x.get("routine") or x.get("strategie"), "texte": x.get("texte"),
                         "origine": x.get("origine"), "inverse": bool(x.get("inverse")), "annule": x.get("annule")} for x in self.journal()],
        })

    async def cycle(self, maintenant, avec_routines=True):
        self.etats = await self.ha.etats()
        await self.lire_decision(maintenant)
        if avec_routines:
            await self.relever_programmations(maintenant)
            await self.tour(maintenant)
        self.sauver()
        await self.publier(maintenant)


async def principal():
    import aiohttp
    try:
        options = json.loads((DONNEES / "options.json").read_text())
    except (OSError, ValueError):
        options = {}
    log.info("GM Pilote %s démarré", VERSION)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        pilote = Pilote(HomeAssistant(session), options)
        prochain = datetime.now(FUSEAU)
        while True:
            maintenant = datetime.now(FUSEAU)
            avec = maintenant >= prochain
            if avec:
                prochain = maintenant + timedelta(seconds=int(pilote.opt["intervalle_secondes"]))
            try:
                await pilote.cycle(maintenant, avec)
            except Exception as err:  # noqa: BLE001 — l'agent ne doit jamais s'arrêter
                log.exception("tour en échec : %s", err)
            await asyncio.sleep(10)


if __name__ == "__main__":
    asyncio.run(principal())
