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

import atelier
from fiches import FICHES_PAR_DEFAUT, FicheRoutine, type_appareil, verifier_fiche
from routines import compagnon_prog, DUREE_PROPOSITION, MODES, analyser_chocs, creer_routines, programmations_observees

VERSION = "0.17.0"
DONNEES = Path(os.environ.get("GM_PILOTE_DATA", "/data"))
FUSEAU = ZoneInfo("Europe/Paris")
ENTITE_ETAT = "sensor.gm_pilote"
ENTITE_DECISION = "input_text.gm_pilote_decision"
SERVICES_AUTORISES = {"switch.turn_on", "switch.turn_off", "light.turn_on", "light.turn_off", "climate.set_temperature",
                      "climate.set_hvac_mode", "climate.set_preset_mode", "cover.open_cover", "cover.close_cover", "cover.set_cover_position", "input_boolean.turn_off"}
INTERDITS = ("lock.", "alarm_control_panel.", "climate.thermostat_")  # serrure, alarme, thermostats Moes de secours
JOURNAL_PUBLIE = 30
# Revenir sur une décision depuis Telegram (Grégory, 11/12/2026) : proposition expirée ou refusée « faite quand même »,
# action annulée « refaite » — pendant 24 h, ensuite la situation a changé
RATTRAPAGE = timedelta(hours=24)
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
    "tarifs_tempo": "Bleu 0.1356 0.1615; Blanc 0.1536 0.1921; Rouge 0.1654 0.7295",   # HC HP, €/kWh : à mettre à jour avec EDF
    "couleur_tempo_demain": "sensor.maison_rte_tempo_prochaine_couleur",
    "tempo_changement": "sensor.maison_rte_tempo_prochaine_couleur_changement",
    "sonde_exterieure": "sensor.chauffage_sonoff_1000a9271b_temperature",
    "sonde_piscine": "sensor.tdeg_piscine_sonoff_10011feb4c_temperature",
    "groupe_5": "sensor.groupe_5_panneaux_puissance",
    "groupe_2": "sensor.groupe_2_panneaux_puissance",
    "rapport_groupes": "input_number.rapport_groupe_2_groupe_5",
    "duree_derogation": "input_number.duree_derogation_pac",
    # Nettoyage de l'historique de Home Assistant chaque nuit (avant la sauvegarde de 4 h 45) : pas d'intérêt à garder
    # longtemps l'état détaillé de la PAC ni celui de GM Pilote (décision de Grégory, 01/12/2026). Statistiques à long
    # terme (énergie) non touchées.
    "nettoyage_heure": "03:30",
    "nettoyage": [
        {"globs": "climate.maison_room_*,sensor.maison_room_*,number.maison_room_*,switch.maison_room_*,binary_sensor.maison_room_*,"
                  "datetime.maison_hub_*,sensor.maison_hub_*,number.maison_hub_*,switch.maison_hub_*", "jours": 3},
        {"globs": "sensor.gm_pilote", "jours": 2},
    ],
}
BATTEMENT = timedelta(minutes=10)  # état republié au moins toutes les 10 min (signe de vie), sinon seulement s'il change
# Inventaire des appareils pilotables : entité, nom, pièce, étage (rendu par Home Assistant)
MODELE_INVENTAIRE = ("{% set ns = namespace(l=[]) %}{% for s in states.climate|list + states.switch|list + states.cover|list"
                     " + states.light|list + states.water_heater|list + states.sensor|selectattr('attributes.device_class',"
                     " 'defined')|selectattr('attributes.device_class', 'eq', 'temperature')|list %}"
                     "{% set ns.l = ns.l + [[s.entity_id, s.name, area_name(s.entity_id), floor_name(s.entity_id)]] %}"
                     "{% endfor %}{{ ns.l | tojson }}")

# Appareils de Home Assistant (hors téléphones vus par la Freebox, qui changent d'identité sans cesse) : id → [nom, pièce,
# fabricant, modèle]. Sert à signaler les appareils ajoutés ou retirés (demande de Grégory, 13/12/2026).
MODELE_APPAREILS = ("{% set ns = namespace(d={}) %}{% for s in states if s.domain != 'device_tracker' %}{% set d = device_id(s.entity_id) %}"
                    "{% if d and d not in ns.d %}{% set ns.d = dict(ns.d, **{d: [device_attr(d, 'name_by_user') or device_attr(d, 'name'),"
                    " area_name(d), device_attr(d, 'manufacturer'), device_attr(d, 'model')]}) %}{% endif %}{% endfor %}{{ ns.d | tojson }}")
# Intégrations « cloud » qui ne découvrent un nouvel appareil qu'au rechargement (Smart Life / Tuya, eWeLink / Sonoff)
INTEGRATIONS_CLOUD = ("tuya", "xtend_tuya", "sonoff")
COMPTEUR_ENERGIE = "sensor.compteur_maison_energie_totale"
APPAREILS_RECENTS = 20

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
        import aiohttp  # import tardif : les tests passent un faux Home Assistant
        # Certains appareils (radiateur Apolline, Tuya) mettent ~25 s à répondre : 90 s pour une commande
        async with self.session.post(f"{self.url}/services/{domaine}/{nom}", headers=self.entetes, json=donnees,
                                     timeout=aiohttp.ClientTimeout(total=90)) as r:
            r.raise_for_status()

    async def carnet(self, debut: datetime, fin: datetime) -> list:
        async with self.session.get(f"{self.url}/logbook/{debut.isoformat()}", headers=self.entetes,
                                    params={"end_time": fin.isoformat()}) as r:
            r.raise_for_status()
            return await r.json()

    async def historique(self, entites, debut: datetime, fin: datetime) -> dict:
        """{entité: [(date, état), …]} triés, sur la période (états minimaux, sans attributs)."""
        if not entites:
            return {}
        params = {"filter_entity_id": ",".join(entites), "end_time": fin.isoformat(), "minimal_response": "", "no_attributes": ""}
        async with self.session.get(f"{self.url}/history/period/{debut.isoformat()}", headers=self.entetes, params=params) as r:
            r.raise_for_status()
            series = await r.json()
        res = {}
        for serie in series:
            if not serie:
                continue
            ent = serie[0]["entity_id"]
            res[ent] = sorted((datetime.fromisoformat(x.get("last_changed") or x["last_updated"]), x["state"]) for x in serie)
        return res

    async def ecouter(self, rappel, evenement="gm_pilote_fiche"):
        """Écoute un événement de Home Assistant (canal WebSocket du Supervisor) ; reconnexion automatique."""
        url = self.url.replace("http", "ws", 1).rsplit("/api", 1)[0] + "/websocket"
        jeton = self.entetes["Authorization"].split(" ", 1)[1]
        while True:
            try:
                async with self.session.ws_connect(url, heartbeat=30) as ws:
                    await ws.receive_json()
                    await ws.send_json({"type": "auth", "access_token": jeton})
                    if (await ws.receive_json()).get("type") != "auth_ok":
                        raise RuntimeError("authentification WebSocket refusée")
                    await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": evenement})
                    async for m in ws:
                        d = json.loads(m.data) if m.type.name == "TEXT" else {}
                        if d.get("type") == "event":
                            rappel(d["event"].get("data") or {})
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                log.warning("écoute des demandes de fiche interrompue (%s), reprise dans 10 s", err)
            await asyncio.sleep(10)

    async def rendre(self, modele: str) -> str:
        async with self.session.post(f"{self.url}/template", headers=self.entetes, json={"template": modele}) as r:
            r.raise_for_status()
            return await r.text()

    async def publier(self, entite: str, etat: str, attributs: dict):
        async with self.session.post(f"{self.url}/states/{entite}", headers=self.entetes,
                                     json={"state": etat, "attributes": attributs}) as r:
            r.raise_for_status()


class Pilote:
    def __init__(self, ha, options: dict, dossier: Path = DONNEES):
        self.ha, self.opt, self.dossier = ha, {**DEFAUTS, **options}, dossier
        self.inventaire, self.sondes, self.inventaire_le = {}, {}, None
        self.fiches_refusees = {}
        self.fichier_memoire = dossier / "memoire.json"
        self.fichier_journal = dossier / "journal.jsonl"
        try:
            self.mem = json.loads(self.fichier_memoire.read_text())
        except (OSError, ValueError):
            self.mem = {}
        if "strategies" in self.mem and "routines" not in self.mem:  # mémoire de la 0.1.0
            self.mem["routines"] = self.mem.pop("strategies")
        for cle, defaut in (("routines", {}), ("propositions", []), ("passees", []), ("compteur", 0), ("pilotes", {})):
            self.mem.setdefault(cle, defaut)
        self.routines = creer_routines(self.opt) + self.charger_fiches()
        self.etats, self.dernier_tour, self.erreur, self.maintenant = {}, None, None, None
        self.demandes_fiche = []
        self._publie, self._publie_etat, self._publie_le = None, None, None          # demandes de l'atelier reçues par l'événement gm_pilote_fiche
        self.mem.setdefault("demandes", [])
        self.programmations, self.programmations_le = self.mem.get("programmations", []), None
        self.appareils_le = None

    # ---------- fiches ----------
    @property
    def dossier_fiches(self):
        return self.dossier / "routines"

    def charger_fiches(self) -> list:
        """Fiches de /data/routines/*.json (créées au premier démarrage avec les fiches par défaut)."""
        d = self.dossier_fiches
        d.mkdir(parents=True, exist_ok=True)
        installees = self.mem.setdefault("fiches_installees", [])
        for f in FICHES_PAR_DEFAUT:  # une fiche par défaut supprimée par Grégory n'est jamais réinstallée
            if f["id"] not in installees:
                if not (d / f"{f['id']}.json").exists():
                    (d / f"{f['id']}.json").write_text(json.dumps(f, ensure_ascii=False, indent=1))
                installees.append(f["id"])
        res, self.fiches_refusees = [], {}
        for chemin in sorted(d.glob("*.json")):
            try:
                f = json.loads(chemin.read_text())
            except ValueError:
                self.fiches_refusees[chemin.stem] = ["fiche illisible"]
                continue
            raisons = verifier_fiche(f, INTERDITS) + (["identifiant différent du nom du fichier"] if f.get("id") != chemin.stem else [])
            if raisons:
                self.fiches_refusees[chemin.stem] = raisons
                log.warning("fiche %s refusée : %s", chemin.stem, raisons)
            else:
                res.append(FicheRoutine(f, self.opt, self.inventaire))
        return res

    def enregistrer_fiche(self, f: dict):
        (self.dossier_fiches / f"{f['id']}.json").write_text(json.dumps(f, ensure_ascii=False, indent=1))

    async def relever_inventaire(self, maintenant):
        """Une fois par heure : pièce, étage et type de chaque appareil (pour les sélecteurs des fiches)."""
        if self.inventaire_le and maintenant - self.inventaire_le < timedelta(hours=1):
            return
        self.inventaire_le = maintenant
        try:
            lignes = json.loads(await self.ha.rendre(MODELE_INVENTAIRE))
        except Exception as err:  # noqa: BLE001 — on garde le dernier inventaire
            log.warning("inventaire illisible : %s", err)
            return
        self.inventaire.clear()
        self.sondes.clear()
        for ent, nom, piece, etage in lignes:
            if ent.startswith("sensor."):
                self.sondes.setdefault(piece, []).append(ent) if piece else None
                continue
            if ent == self.opt["pac_absence"]:
                continue
            t = type_appareil(ent, nom, piece, INTERDITS)
            if t:
                self.inventaire[ent] = {"nom": nom, "piece": piece, "etage": etage, "type": t}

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
        ligne.setdefault("fil", ligne["id"])   # fil = l'histoire d'une décision (proposition → action → annulée → refaite)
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
        permis = set(routine.appareils()) | set((getattr(routine, "fiche", None) and self._mem(routine).get("photo") or {}))
        permis |= {c for c in map(compagnon_prog, permis) if c}   # interrupteur « Mode Prog » des zones de la PAC pilotées
        permis |= set(routine.indicateurs())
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
        elif service.startswith("cover."):
            s["state"] = "closed" if service == "cover.close_cover" else "open"

    async def executer(self, maintenant, d, origine="automatique", proposition=None, **plus):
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
        echecs = []
        for e in etapes:   # un appareil qui ne répond pas ne bloque pas les autres (jour rouge du 07/12/2026)
            donnees = e.get("donnees") or {}
            try:
                await self.ha.appeler(e["service"], {"entity_id": e["entite"], **donnees})
            except Exception as err:  # noqa: BLE001
                log.warning("%s %s : %r", e["service"], e["entite"], err)
                echecs.append(e["entite"])
                continue
            self._apres_service(e["service"], e["entite"], donnees)
        if echecs:
            noms = ", ".join(dict.fromkeys((self.inventaire.get(x) or {}).get("nom") or x for x in echecs))
            await self.noter(maintenant, routine.id, f"⚠️ {routine.nom} : sans réponse de {noms} (le reste est fait)")
        self._pilotes(routine, d)
        routine.executee(d, self._mem(routine), maintenant)
        await self.refleter_indicateur(routine, d)
        return await self.noter(maintenant, routine.id, d["texte"], origine=origine, etapes=etapes,
                                inverse=d.get("inverse"), cle=d.get("cle"), proposition=proposition,
                                **({"fil": proposition} if proposition else {}), **plus)

    async def refleter_indicateur(self, routine, d):
        """Une fiche peut tenir un indicateur à jour (ex. « jour rouge actif ») : allumé au début, éteint à la fin."""
        ind = isinstance(routine, FicheRoutine) and routine.fiche.get("indicateur")
        if ind and d.get("cle") in ("debut", "fin"):
            service = "input_boolean.turn_on" if d["cle"] == "debut" else "input_boolean.turn_off"
            await self.ha.appeler(service, {"entity_id": ind})
            self.etats.setdefault(ind, {})["state"] = "on" if d["cle"] == "debut" else "off"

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
        passee = None if prop else next((p for p in self._passees(maintenant) if p["id"] == ident), None)
        if verbe == "accepter" and passee:   # expirée ou refusée : faite quand même (toujours revérifiée par executer)
            self.mem["passees"].remove(passee)
            for p in [p for p in props if p["routine"] == passee["routine"] and p.get("cle") == passee.get("cle")]:
                props.remove(p)
                await self._notifier_retrait(p)
            await self.executer(maintenant, {**passee, "texte": f"Fait quand même : {passee['texte']}"}, origine="utilisateur", proposition=passee["id"])
        elif verbe in ("accepter", "refuser") and prop:
            props.remove(prop)
            routine = self._routine(prop["routine"])
            if verbe == "accepter":
                await self.executer(maintenant, prop, origine="utilisateur", proposition=prop["id"])
            else:
                routine.refusee(prop["cle"], self._mem(routine), maintenant)
                self._garder_passee(prop, "refusee", maintenant)
                await self.noter(maintenant, routine.id, f"Proposition refusée : {prop['texte']}", origine="utilisateur", fil=prop["id"])
            await self._notifier_retrait(prop)
        elif verbe in ("mode", "regler"):
            await self.regler_fiche(maintenant, verbe, ident)
        elif verbe == "rechercher" and ident == "appareils":   # bouton de GM Home : recharger les intégrations cloud tout de suite
            await self.rechercher_appareils(maintenant, "demande de Grégory")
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
            await self.noter(maintenant, routine.id, f"Annulé : {ligne['texte']}", origine="utilisateur", etapes=inverse, annule=ligne["id"],
                             fil=ligne.get("fil") or ligne["id"])
        elif verbe == "refaire":   # action annulée, refaite à l'identique (garde-fous et priorités revérifiés par executer)
            lignes = self.journal(limite=500)
            ligne = next((x for x in lignes if x["id"] == ident), None)
            if ligne and ligne.get("annule"):   # identifiant de la ligne « Annulé » : on refait l'action d'origine
                ident = ligne["annule"]
                ligne = next((x for x in lignes if x["id"] == ident), None)
            annul = next((x for x in lignes if ligne and x.get("annule") == ident), None)
            deja = ligne and any(x.get("refait") == ident for x in lignes)
            routine = self._routine((ligne or {}).get("routine") or "")
            if not ligne or not annul or deja or not routine or not ligne.get("etapes") \
                    or maintenant - datetime.fromisoformat(annul["le"]) > RATTRAPAGE:   # 24 h après l'annulation
                log.info("refaire ignoré : %s", ident)
                return
            texte = ligne["texte"].removeprefix("Fait quand même : ").removeprefix("Refait : ")
            await self.executer(maintenant, {"routine": routine.id, "etapes": ligne["etapes"], "inverse": ligne.get("inverse"),
                                             "cle": ligne.get("cle"), "texte": f"Refait : {texte}"},
                                origine="utilisateur", refait=ident, fil=ligne.get("fil") or ligne["id"])
        else:
            log.info("décision ignorée (inconnue ou périmée) : %s", brut)

    async def regler_fiche(self, maintenant, verbe, ident):
        """« mode:<fiche>:<Mode> » ou « regler:<fiche>:<réglage>:<valeur> » (écrits par GM Home ou Hector)."""
        morceaux = ident.split(":")
        routine = self._routine(morceaux[0])
        if not isinstance(routine, FicheRoutine):
            return
        f = json.loads(json.dumps(routine.fiche))
        if verbe == "mode" and len(morceaux) == 2 and morceaux[1] in MODES:
            f["mode"], texte = morceaux[1], f"Mode : {morceaux[1]}"
        elif verbe == "regler" and len(morceaux) >= 3 and morceaux[1] in (f.get("reglages") or {}):
            r, brut = f["reglages"][morceaux[1]], ":".join(morceaux[2:])
            if r.get("type") == "heure":
                valeur = brut
            else:
                v = _nombre(brut.replace(",", "."))
                if v is None or not (float(r.get("min", -1e9)) <= v <= float(r.get("max", 1e9))):
                    return await self.noter(maintenant, routine.id, f"Réglage refusé : {r['nom']} = {brut} (hors limites)")
                valeur = v
            r["valeur"], texte = valeur, f"Réglage : {r['nom']} = {brut}"
        else:
            return
        if verifier_fiche(f, INTERDITS):
            return
        self.enregistrer_fiche(f)
        routine.fiche = f
        await self.noter(maintenant, routine.id, f"{routine.nom} — {texte}", origine="utilisateur")

    def _garder_passee(self, prop, etat, maintenant):
        """Proposition expirée ou refusée : gardée 24 h pour pouvoir la faire quand même (Telegram, Hector, GM Home)."""
        self.mem["passees"] = [p for p in self._passees(maintenant) if p["id"] != prop["id"]] + [
            {**prop, "etat": etat, "fin": maintenant.isoformat(timespec="seconds")}]

    def _passees(self, maintenant):
        self.mem["passees"] = [p for p in self.mem.get("passees", []) if maintenant - datetime.fromisoformat(p["fin"]) <= RATTRAPAGE]
        return self.mem["passees"]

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
            "tempo": self.couleur_du_jour(),
            "delestage_en_cours": bool((self._etat("input_text.delestage_en_cours") or "").strip(" ,")),
            "jour_rouge_actif": self._etat("input_boolean.delestage_jour_rouge_actif") == "on",
            "tempo_demain": self._etat(o["couleur_tempo_demain"]),
            "duree_derogation_h": self.duree_derogation(),
            **self.modes_maison(),
            "temperatures": self.temperatures(),
            "pris_par_plus_prioritaire": self.pris_par_plus_prioritaire,
        }

    def couleur_du_jour(self):
        """Couleur Tempo du jour en cours : dès l'heure de changement passée, la couleur annoncée la veille (le capteur
        « couleur actuelle » de RTE peut se mettre à jour quelques minutes après 6 h)."""
        chg, maintenant = self._etat(self.opt["tempo_changement"]), self.maintenant or datetime.now(FUSEAU)
        try:
            if chg and datetime.fromisoformat(chg) <= maintenant:
                return self._etat(self.opt["couleur_tempo_demain"])
        except ValueError:
            pass
        return self._etat(self.opt["couleur_tempo"])

    def pris_par_plus_prioritaire(self, entite, priorite):
        autre = self._routine(self.mem["pilotes"].get(entite, ""))
        return bool(autre) and autre.priorite < priorite

    def temperatures(self):
        """Sondes lisibles par les fiches : extérieur, piscine, et chaque pièce (sonde Moes corrigée d'abord)."""
        t = {}
        for nom, ent in (("exterieur", self.opt["sonde_exterieure"]), ("piscine", self.opt["sonde_piscine"])):
            v = _nombre(self._etat(ent))
            if v is not None:
                t[nom] = v
        for piece, ents in self.sondes.items():
            for ent in sorted(ents, key=lambda e: "moes" not in e):
                v = _nombre(self._etat(ent))
                if v is not None and 3 <= v <= 35 and not any(m in ent for m in ("minimale", "consigne", "cpu", "disque")):
                    t[piece] = v
                    break
        return t

    def modes_maison(self):
        """Modes communs (lus par toutes les routines, publiés pour GM Home) et routines en cours."""
        pr = self.mem["routines"].get("presence", {})
        tels = pr.get("telephones") or {}
        vide = None if not tels.get("coches") else tels.get("presents", 0) == 0
        modes = set()
        if vide is not None:
            modes.add("vide" if vide else "occupee")
        if pr.get("horsgel"):
            modes.add("absence_longue")
        if self._etat("input_boolean.mode_location") == "on":
            modes.add("location")
        if self._etat("input_boolean.delestage_jour_rouge_actif") == "on":
            modes.add("jour_rouge")
        if (self._etat("input_text.delestage_en_cours") or "").strip(" ,"):
            modes.add("delestage")
        en_cours = {r.id for r in self.routines if r.resume(self._mem(r)).get("en_cours")}
        en_cours |= {"jour_rouge"} if "jour_rouge" in modes else set()
        en_cours |= {"puissance_maximale"} if "delestage" in modes else set()
        depuis = pr.get("_absent")
        return {"modes": modes, "en_cours": en_cours,
                "presence": {"vide": vide, "depuis": datetime.fromisoformat(depuis) if depuis and vide else None}}

    def reglages(self, routine):
        if isinstance(routine, FicheRoutine):
            return {"mode": routine.fiche.get("mode", "Désactivé")}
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

    def duree_derogation(self):
        v = _nombre(self._etat(self.opt["duree_derogation"]))
        return v if v and 1 <= v <= 24 else 2.0

    async def recopier_derogation(self, maintenant):
        """Durée de dérogation réglée dans GM Home (2 h par défaut) recopiée dans chaque zone de la PAC : hors routine, la
        PAC applique la même durée avant que la programmation reprenne la main."""
        if _nombre(self._etat(self.opt["duree_derogation"])) is None:
            return
        v = self.duree_derogation()
        for z in self.opt["zones_pac"]:
            n = "number." + z[len("climate."):].replace("_climatisation", "_duree_delegation_z1")
            actuel = _nombre(self._etat(n))
            if actuel is not None and actuel != v:
                await self.ha.appeler("number.set_value", {"entity_id": n, "value": v})
                self.etats.setdefault(n, {})["state"] = str(v)
                await self.noter(maintenant, "pac", f"Durée de dérogation de la PAC : {actuel:g} h → {v:g} h ({(self.etats.get(z) or {}).get('attributes', {}).get('friendly_name') or z})")

    async def nettoyer(self, maintenant):
        """Chaque nuit à l'heure réglée : historique détaillé de la PAC et de GM Pilote purgé au-delà de N jours."""
        h, m = (int(x) for x in str(self.opt.get("nettoyage_heure", "03:30")).split(":"))
        jour = maintenant.date().isoformat()
        if self.mem.get("nettoye_le") == jour or (maintenant.hour, maintenant.minute) < (h, m):
            return
        self.mem["nettoye_le"] = jour
        for regle in self.opt.get("nettoyage") or []:
            globs = [g.strip() for g in str(regle.get("globs", "")).split(",") if g.strip()]
            if not globs:
                continue
            try:
                await self.ha.appeler("recorder.purge_entities", {"entity_globs": globs, "keep_days": int(regle.get("jours", 3))})
            except Exception as err:  # noqa: BLE001
                log.warning("nettoyage impossible : %s", err)
                continue
            await self.noter(maintenant, "nettoyage", f"Historique nettoyé (gardé {int(regle.get('jours', 3))} j) : {', '.join(globs)[:120]}")

    async def rechercher_appareils(self, maintenant, raison):
        """Recharge les intégrations cloud (Tuya, Sonoff…) pour qu'elles découvrent les appareils ajoutés dans leur appli,
        puis relève les appareils 3 min plus tard (le temps du rechargement)."""
        faits = []
        for integ in INTEGRATIONS_CLOUD:
            try:
                ent = (await self.ha.rendre(f"{{{{ integration_entities('{integ}') | first | default('') }}}}")).strip()
                if ent:
                    await self.ha.appeler("homeassistant.reload_config_entry", {"entity_id": ent})
                    faits.append(integ)
            except Exception as err:  # noqa: BLE001
                log.warning("rechargement de %s impossible : %s", integ, err)
        self.mem["recherche_le"] = maintenant.isoformat()
        # Vérification 15 min plus tard : le rechargement de Tuya a déjà figé l'énergie du compteur (19/12/2026, 3 h 40 → 11 h 20)
        self.mem["verif_compteur"] = {"le": maintenant.isoformat(), "energie": self._etat(COMPTEUR_ENERGIE)}
        self.appareils_le = maintenant - timedelta(hours=1) + timedelta(minutes=3)
        await self.noter(maintenant, "appareils", f"Recherche de nouveaux appareils ({raison}) : {', '.join(faits) or 'aucune intégration'} rechargée(s)")

    async def verifier_compteur(self, maintenant):
        """15 min après une recherche d'appareils : l'énergie du compteur doit avoir avancé si la maison soutire du courant."""
        v = self.mem.get("verif_compteur")
        if not v or maintenant - datetime.fromisoformat(v["le"]) < timedelta(minutes=15):
            return
        del self.mem["verif_compteur"]
        p = _nombre(self._etat(self.opt["puissance_reseau"]))
        if p is not None and p > 150 and self._etat(COMPTEUR_ENERGIE) == v.get("energie"):
            await self.noter(maintenant, "appareils", "⚠️ Compteur : l'énergie cumulée ne bouge plus depuis la recherche d'appareils "
                             f"(maison à {round(p)} W) — mesure figée, l'historique de consommation sera faux", cle="mesure_figee")

    async def relever_appareils(self, maintenant):
        """Une fois par heure : appareils ajoutés ou retirés depuis le dernier relevé → journal (alerte Hector par GM Home).
        Plus de rechargement de nuit des intégrations cloud (19/12/2026 : celui de 3 h 40 a figé l'énergie du compteur
        Tuya jusqu'à 11 h 20, faux pic de 8,2 kWh) : seulement sur demande (bouton « Chercher » de GM Home), puis contrôle
        du compteur 15 min après."""
        await self.verifier_compteur(maintenant)
        if self.appareils_le and maintenant - self.appareils_le < timedelta(hours=1):
            return
        self.appareils_le = maintenant
        try:
            actuels = json.loads(await self.ha.rendre(MODELE_APPAREILS))
        except Exception as err:  # noqa: BLE001 — on garde le dernier relevé
            log.warning("appareils illisibles : %s", err)
            return
        if not isinstance(actuels, dict) or not actuels:   # réponse inattendue ou Home Assistant qui démarre : rien à conclure
            return
        connus = self.mem.get("appareils")
        self.mem["appareils"] = actuels
        if connus is None:   # premier relevé : référence, rien à signaler
            return

        def regrouper(ids, source):   # un appareil Tuya apparaît deux fois (Tuya et Xtend Tuya) : un seul signalement par nom
            vus = {}
            for i in ids:
                nom, piece, fab, modele = (source[i] + [None] * 4)[:4]
                cle = str(nom or i).strip()
                vus.setdefault(cle, {"nom": cle, "piece": piece, "fabricant": fab, "modele": str(modele or "").replace("(unsupported)", "").strip() or None})
            return list(vus.values())
        nouveaux = regrouper([i for i in actuels if i not in connus], actuels)
        retires = regrouper([i for i in connus if i not in actuels], connus)
        noms_actuels = {str(v[0] or "").strip() for v in actuels.values()}
        retires = [x for x in retires if x["nom"] not in noms_actuels]   # remplacé par un appareil du même nom : pas « retiré »
        recents = self.mem.setdefault("appareils_recents", [])
        for quoi, liste in (("ajoute", nouveaux), ("retire", retires)):
            for a in liste:
                detail = " — ".join(x for x in (a["fabricant"], a["modele"]) if x)
                if quoi == "ajoute":
                    texte = f"Nouvel appareil : {a['nom']}" + (f" ({detail})" if detail else "") + (f", pièce {a['piece']}" if a["piece"] else ", à ranger dans une pièce")
                else:
                    texte = f"Appareil retiré : {a['nom']}" + (f" ({detail})" if detail else "")
                await self.noter(maintenant, "appareils", texte, cle=f"appareil_{quoi}")
                recents.append({"le": maintenant.isoformat(timespec="minutes"), "quoi": quoi, **a})
        del recents[:-APPAREILS_RECENTS]

    async def apprendre_rapport(self, maintenant):
        """Rapport de production groupe 2 / groupe 5 (sert à estimer la production quand un groupe ne répond plus,
        capteur « Production solaire » de Home Assistant). Les deux groupes n'ont pas tout à fait la même orientation : le
        rapport est calculé sur des JOURNÉES ENTIÈRES (Grégory, 13/12/2026) — énergie de chaque groupe intégrée du lever au
        coucher, journée retenue seulement si aucun groupe n'a manqué plus de 30 min pendant que l'autre produisait et si
        le groupe 5 a fait au moins 0,2 kWh — puis sur les 30 dernières journées retenues (somme groupe 2 / somme
        groupe 5), à partir de 3 journées."""
        g5, g2 = _nombre(self._etat(self.opt["groupe_5"])), _nombre(self._etat(self.opt["groupe_2"]))
        m = self.mem.get("rapport") or {}
        if "jours" not in m:   # mémoire de l'ancienne méthode (mesures instantanées) : on repart de zéro
            m = {"jours": []}
        self.mem["rapport"] = m
        jour = maintenant.date().isoformat()
        if m.get("jour") != jour:
            if m.get("jour"):
                await self._cloturer_journee(maintenant, m)
            m.update(jour=jour, e2=0.0, e5=0.0, trou=0.0, dernier=None)
        dernier = datetime.fromisoformat(m["dernier"]) if m.get("dernier") else None
        m["dernier"] = maintenant.isoformat()
        if not dernier:
            return
        pas = min((maintenant - dernier).total_seconds(), 120)
        if g5 is not None and g2 is not None:
            m["e5"] += max(g5, 0) * pas / 3600
            m["e2"] += max(g2, 0) * pas / 3600
        elif (g5 or 0) > 20 or (g2 or 0) > 20:   # un groupe muet pendant que l'autre produit
            m["trou"] += pas

    RAPPORT_JOURS, RAPPORT_MINI_JOURS = 30, 3

    async def _cloturer_journee(self, maintenant, m):
        e2, e5, trou = m.get("e2", 0), m.get("e5", 0), m.get("trou", 0)
        if trou > 1800 or e5 < 200:
            log.info("rapport des groupes : journée du %s écartée (trou %d min, groupe 5 %d Wh)", m["jour"], trou / 60, e5)
            return
        m["jours"] = (m["jours"] + [{"jour": m["jour"], "e2": round(e2), "e5": round(e5)}])[-self.RAPPORT_JOURS:]
        if len(m["jours"]) < self.RAPPORT_MINI_JOURS:
            return
        nouveau = round(min(3.0, max(0.1, sum(x["e2"] for x in m["jours"]) / sum(x["e5"] for x in m["jours"]))), 2)
        actuel = _nombre(self._etat(self.opt["rapport_groupes"])) or 0.5
        if abs(nouveau - actuel) >= 0.01:
            await self.ha.appeler("input_number.set_value", {"entity_id": self.opt["rapport_groupes"], "value": nouveau})
            await self.noter(maintenant, "production", f"Rapport groupe 2 / groupe 5 ajusté : {actuel:g} → {nouveau:g} "
                             f"(sur {len(m['jours'])} journées entières, la dernière : {e2 / 1000:.2f} / {e5 / 1000:.2f} kWh)".replace(".", ","))

    async def tour(self, maintenant):
        obs = self.observations()
        self.erreur = None if _nombre(self._etat(self.opt["puissance_reseau"])) is not None else "compteur de la maison indisponible"
        props = self.mem["propositions"]
        for p in [p for p in props if datetime.fromisoformat(p["expire"]) <= maintenant]:
            props.remove(p)
            self._garder_passee(p, "expiree", maintenant)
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
                         "expire": d.get("expire") or (maintenant + DUREE_PROPOSITION).isoformat(timespec="seconds")}
                    props.append(p)
                    await self.noter(maintenant, routine.id, f"Proposé : {d['texte']}", proposition=p["id"], fil=p["id"])
                    try:
                        await self.ha.appeler("persistent_notification.create", {
                            "notification_id": p["id"], "title": f"GM Pilote : {routine.nom}",
                            "message": f"{d['texte']}. À valider dans GM Home."})
                    except Exception:  # noqa: BLE001
                        pass
                elif d["type"] == "retirer" and existante:
                    props.remove(existante)
                    await self._notifier_retrait(existante)
                elif d["type"] == "liberer":
                    self._pilotes(routine, d)
                    if d.get("cle"):
                        routine.executee(d, mem, maintenant)
                        await self.refleter_indicateur(routine, d)
                elif d["type"] == "noter":
                    await self.noter(maintenant, routine.id, d["texte"], **({"cle": d["cle"]} if d.get("cle") else {}))
                elif d["type"] == "rappeler":  # rappel pour Grégory seulement (préconisation)
                    await self.noter(maintenant, routine.id, f"Rappel : {d['texte']}", cle="rappel")  # → alerte Hector (GM Home)
                    try:
                        await self.ha.appeler("persistent_notification.create", {"title": f"GM Pilote : {routine.nom}", "message": d["texte"]})
                    except Exception:  # noqa: BLE001
                        pass
        self.dernier_tour = maintenant

    async def publier(self, maintenant):
        routines = {}
        for r in self.routines:
            routines[r.id] = {"nom": r.nom, "mode": self.reglages(r)["mode"], "priorite": r.priorite, "niveau": r.niveau,
                              "appareils": r.appareils(), **r.resume(self._mem(r))}
        attributs = {
            "friendly_name": "GM Pilote", "icon": "mdi:robot", "version": VERSION, "erreur": self.erreur,
            "dernier_tour": self.dernier_tour.isoformat(timespec="seconds") if self.dernier_tour else None,
            "routines": routines,
            "pilotes": self.mem["pilotes"],
            "modes": sorted(self.modes_maison()["modes"]),
            "demandes": self.mem["demandes"],
            "inventaire": {e: [i["nom"], i["type"], i["piece"], i["etage"]] for e, i in sorted(self.inventaire.items())},
            "fiches_refusees": self.fiches_refusees,
            "chocs": analyser_chocs(self.routines, self.etats, self.programmations,
                                    remplacees={r.id for r in self.routines if isinstance(r, FicheRoutine) and r.fiche.get("mode") != "Désactivé"}),
            "programmations": self.programmations,
            "appareils": {"nombre": len(self.mem.get("appareils") or {}), "recents": self.mem.get("appareils_recents", []),
                          "recherche_le": self.mem.get("recherche_le")},
            "propositions": [{k: p[k] for k in ("id", "routine", "texte", "cree", "expire")} for p in self.mem["propositions"]],
            "passees": [{k: p.get(k) for k in ("id", "routine", "texte", "etat", "fin")} for p in self._passees(maintenant)],
            "journal": [{"id": x.get("id"), "le": x.get("le"), "routine": x.get("routine") or x.get("strategie"), "texte": x.get("texte"), "cle": x.get("cle"),
                         "origine": x.get("origine"), "inverse": bool(x.get("inverse")), "annule": x.get("annule"),
                         "refait": x.get("refait"), "fil": x.get("fil") or x.get("id"), "action": bool(x.get("etapes"))} for x in self.journal()],
        }
        # Chaque publication est une ligne dans la base de Home Assistant : on ne republie que si l'état a changé
        # (ou toutes les 10 min, pour le signe de vie lu par la surveillance) — 01/12/2026 : 120 lignes de 15 Ko par heure avant.
        empreinte = json.dumps({k: v for k, v in attributs.items() if k != "dernier_tour"}, sort_keys=True, ensure_ascii=False, default=str)
        etat = "erreur" if self.erreur else "ok"
        if empreinte == self._publie and etat == self._publie_etat and self._publie_le and maintenant - self._publie_le < BATTEMENT:
            return
        await self.ha.publier(ENTITE_ETAT, etat, attributs)
        self._publie, self._publie_etat, self._publie_le = empreinte, etat, maintenant

    def recevoir_demande(self, donnees):
        if len(self.demandes_fiche) < 20:
            self.demandes_fiche.append(donnees)

    async def traiter_demandes(self, maintenant):
        while self.demandes_fiche:
            donnees = self.demandes_fiche.pop(0)
            try:
                res = await atelier.traiter(self, maintenant, donnees)
            except Exception as err:  # noqa: BLE001
                log.exception("demande de fiche en échec")
                res = {"demande": str(donnees.get("demande") or ""), "ok": False, "raisons": [f"erreur : {err}"]}
            self.mem["demandes"] = (self.mem["demandes"] + [res])[-5:]

    async def cycle(self, maintenant, avec_routines=True):
        self.maintenant = maintenant
        self.etats = await self.ha.etats()
        await self.lire_decision(maintenant)
        await self.relever_inventaire(maintenant)
        await self.traiter_demandes(maintenant)
        if avec_routines:
            await self.relever_inventaire(maintenant)
            await self.relever_programmations(maintenant)
            await self.relever_appareils(maintenant)
            await self.apprendre_rapport(maintenant)
            await self.recopier_derogation(maintenant)
            await self.nettoyer(maintenant)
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
        ha = HomeAssistant(session)
        pilote = Pilote(ha, options)
        asyncio.create_task(ha.ecouter(pilote.recevoir_demande))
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
