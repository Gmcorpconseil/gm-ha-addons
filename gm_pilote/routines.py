"""Routines de GM Pilote : calculs déterministes, sans réseau, testés (tests/test_pilote.py).

Une routine est une **fiche** : nom, priorité, appareils qu'elle a le droit de toucher, mode (Automatique / Me proposer /
Désactivé) et réglages rangés dans Home Assistant (modifiables depuis GM Home). Son comportement vient d'une **brique**
(une classe ci-dessous) ; d'autres routines pourront réutiliser les mêmes briques avec d'autres réglages.

`decider(obs, mem, reg, maintenant)` reçoit les observations (`obs["etats"]` : états bruts de Home Assistant), sa
mémoire (gardée sur disque), ses réglages et l'heure ; elle renvoie des décisions :
  {"type": "agir" | "proposer" | "retirer" | "noter", "routine", "cle", "texte",
   "etapes": [{"service", "entite", "donnees"}], "inverse": [...] | None, "prendre": [...], "liberer": [...]}
- agir : mode Automatique (la routine réglée par Grégory vaut validation, règle commune 4), ou action protectrice
  (arrêt d'une chauffe, retour au confort) toujours automatique ;
- proposer : mode Me proposer, carte de confirmation dans GM Home (valable `DUREE_PROPOSITION`) ;
- retirer : la proposition `cle` n'a plus lieu d'être ; noter : simple ligne de journal.
`prendre` / `liberer` : appareils dont la routine devient (ou cesse d'être) le pilote. Un appareil n'a qu'un pilote à la
fois ; une routine moins prioritaire ne peut pas le lui prendre (arbitrage dans pilote.py).
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

MODES = ("Automatique", "Me proposer", "Désactivé")
FUSEAU = ZoneInfo("Europe/Paris")
DUREE_PROPOSITION = timedelta(minutes=15)
# Qui l'emporte en cas de choc (le plus petit gagne) — décision de Grégory du 30/11/2026
PRIORITES = {"garde-fous": 1, "delestage": 2, "location": 3, "presence": 4, "optimisation": 5}
# Ordre à l'intérieur d'un même niveau : « Jour rouge l'emporte sur Puissance maximale » (Grégory, 30/11/2026). Sans
# cet ordre, les deux délestages étaient « à égalité » : un choc à trancher sur tous les appareils de chauffage.
ORDRE_DANS_NIVEAU = {"jour_rouge": 0, "puissance_maximale": 1}


def priorite_de(niveau, ident) -> float:
    return PRIORITES[niveau] + ORDRE_DANS_NIVEAU.get(ident, 0) / 10


def _depuis(mem: dict, cle: str, condition: bool, maintenant: datetime) -> timedelta:
    """Durée pendant laquelle `condition` est vraie sans interruption (mémorisée sous `cle`)."""
    if not condition:
        mem.pop(cle, None)
        return timedelta(0)
    debut = mem.setdefault(cle, maintenant.isoformat())
    return maintenant - datetime.fromisoformat(debut)


def _date(mem: dict, cle: str):
    v = mem.get(cle)
    return datetime.fromisoformat(v) if v else None


def _nombre(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------------------------------------------
# Zones de la PAC Atlantic (Cozytouch) : en programmation, une consigne n'est qu'une DÉROGATION (durée réglée dans la PAC,
# 2 h par défaut) ; la programmation reprend ensuite. Décision de Grégory (01/12/2026) : une routine passe la zone en
# manuel (interrupteur « Mode Prog » de la zone) le temps de la routine, puis remet l'état exact d'avant ; un geste de
# Grégory pendant la routine tient la durée de dérogation, puis la consigne de la routine revient.
GRACE = timedelta(minutes=3)  # délai de mise à jour des clouds après une action : pas de « maintien » pendant ce temps


def compagnon_prog(entite: str):
    """Interrupteur « Mode Prog » d'une zone de la PAC (climate.maison_room_N_climatisation → switch.maison_room_N_mode_prog)."""
    if entite.startswith("climate.") and entite.endswith("_climatisation"):
        return "switch." + entite[len("climate."):-len("_climatisation")] + "_mode_prog"
    return None


def photo_appareil(etats, ent):
    s = etats.get(ent) or {}
    a = s.get("attributes") or {}
    p = {"state": s.get("state"), "temperature": a.get("temperature"), "preset_mode": a.get("preset_mode"),
         "current_position": a.get("current_position")}
    c = compagnon_prog(ent)
    if c and c in etats:
        p["prog"] = (etats.get(c) or {}).get("state")
    return p


def etapes_consigne(etats, ent, cible):
    """Consigne durable : zone en programmation → d'abord en manuel (sinon la programmation reprend au bout de la dérogation)."""
    e = []
    c = compagnon_prog(ent)
    if c and (etats.get(c) or {}).get("state") == "on":
        e.append({"service": "switch.turn_off", "entite": c})
    e.append({"service": "climate.set_temperature", "entite": ent, "donnees": {"temperature": cible}})
    return e


def restaurer_appareil(ent, p):
    """Remet un appareil dans l'état de sa photo (mode, consigne, programmation, position)."""
    d, etapes = ent.split(".")[0], []
    etat = p.get("state") or p.get("hvac_mode")
    if d in ("switch", "light"):
        etapes.append({"service": f"{d}.turn_{'on' if etat == 'on' else 'off'}", "entite": ent})
    elif d == "climate":
        etapes.append({"service": "climate.set_hvac_mode", "entite": ent, "donnees": {"hvac_mode": etat}})
        c = compagnon_prog(ent)
        if etat != "off":
            if p.get("prog") == "on" and c:
                etapes.append({"service": "switch.turn_on", "entite": c})        # la programmation reprend la main
            elif p.get("prog") is None and p.get("preset_mode") not in ("none", "override", None):
                etapes.append({"service": "climate.set_preset_mode", "entite": ent, "donnees": {"preset_mode": p["preset_mode"]}})
            elif p.get("temperature") is not None:
                etapes.append({"service": "climate.set_temperature", "entite": ent, "donnees": {"temperature": p["temperature"]}})
    elif d == "cover":
        if p.get("current_position") is not None:
            etapes.append({"service": "cover.set_cover_position", "entite": ent, "donnees": {"position": p["current_position"]}})
        else:
            etapes.append({"service": "cover.open_cover" if etat == "open" else "cover.close_cover", "entite": ent})
    return etapes


def maintenir(routine, etats, mem, maintenant, duree_derogation_h):
    """Pendant une routine : chaque zone garde la consigne voulue (`mem["cibles"]` : {zone: {hvac, temp}}).
    Programmation revenue d'elle-même → consigne remise aussitôt ; geste de Grégory → respecté pendant la durée de
    dérogation, puis consigne de la routine remise. Renvoie des décisions « maintien » (toujours automatiques)."""
    d, gestes, agi = [], mem.setdefault("gestes", {}), mem.setdefault("agi_le", {})
    for ent, c in (mem.get("cibles") or {}).items():
        s = etats.get(ent) or {}
        st, at = s.get("state"), s.get("attributes") or {}
        if st in (None, "unavailable", "unknown") or (agi.get(ent) and maintenant - datetime.fromisoformat(agi[ent]) < GRACE):
            continue
        comp = compagnon_prog(ent)
        prog = bool(comp) and (etats.get(comp) or {}).get("state") == "on"
        temp = _nombre(at.get("temperature"))
        ecart = st != c["hvac"] or (c.get("temp") is not None and temp != c["temp"])
        raison = None
        if prog and c["hvac"] != "off":
            raison = "la programmation a repris la main"
        elif ecart:
            debut = gestes.setdefault(ent, maintenant.isoformat())
            if maintenant - datetime.fromisoformat(debut) >= timedelta(hours=duree_derogation_h):
                raison = f"fin de la dérogation de {duree_derogation_h:g} h"
        else:
            gestes.pop(ent, None)
        if raison:
            etapes = [] if st == c["hvac"] else [{"service": "climate.set_hvac_mode", "entite": ent, "donnees": {"hvac_mode": c["hvac"]}}]
            if c["hvac"] != "off" and c.get("temp") is not None:
                etapes += etapes_consigne(etats, ent, c["temp"])
            elif prog:
                etapes.append({"service": "switch.turn_off", "entite": comp})
            if etapes:
                gestes.pop(ent, None)
                d.append(routine._decision("Automatique", "maintien", f"{routine.nom} : consigne remise ({raison})", etapes, None,
                                           auto=True, appareil=ent))
    return d


class Routine:
    id = nom = mode_entite = ""
    niveau = "optimisation"
    reglages: dict = {}

    def __init__(self, options: dict):
        self.opt = options

    @property
    def priorite(self) -> float:
        return priorite_de(self.niveau, self.id)

    def appareils(self) -> list:
        return []

    def indicateurs(self) -> list:
        """Interrupteurs internes (input_boolean) que la routine peut basculer elle-même (ex. absence déclarée)."""
        return []

    def programmations_prevues(self) -> list:
        """Appareils dont la programmation de l'appli du fabricant est voulue à côté de la routine (filet de sécurité)."""
        return []

    def _decision(self, mode, cle, texte, etapes, inverse=None, auto=False, **plus):
        return {"type": "agir" if auto or mode == "Automatique" else "proposer", "routine": self.id, "cle": cle,
                "texte": texte, "etapes": etapes, "inverse": inverse, **plus}

    def _retirer(self, *cles):
        return [{"type": "retirer", "routine": self.id, "cle": c} for c in cles]

    def executee(self, decision, mem, maintenant):
        pass

    @staticmethod
    def noter_action(decision, mem, maintenant):
        """Heure de la dernière action sur chaque appareil (délai de grâce du maintien)."""
        agi = mem.setdefault("agi_le", {})
        for e in decision.get("etapes") or []:
            agi[e["entite"]] = maintenant.isoformat()

    def annulee(self, decision, mem, maintenant):
        """Grégory a annulé une action : la routine se met en retrait une heure."""
        mem["refus_jusqu"] = (maintenant + timedelta(hours=1)).isoformat()

    def refusee(self, cle, mem, maintenant):
        mem["refus_jusqu"] = (maintenant + timedelta(hours=1)).isoformat()

    def en_retrait(self, mem, maintenant):
        return bool(mem.get("refus_jusqu")) and _date(mem, "refus_jusqu") > maintenant

    def resume(self, mem) -> dict:
        return {}


TARIFS_TEMPO = "Bleu 0.1356 0.1615; Blanc 0.1536 0.1921; Rouge 0.1654 0.7295"   # €/kWh TTC : HC HP (relevés le 04/12/2026)


def tarifs_tempo(texte):
    """« Bleu 0.1356 0.1615; Blanc … » → {"Bleu": (hc, hp), …} ; la table par défaut complète ce qui manque."""
    table = {}
    for texte_ in (TARIFS_TEMPO, texte or ""):
        for bloc in texte_.split(";"):
            m = bloc.replace(",", ".").split()
            if len(m) == 3 and _nombre(m[1]) and _nombre(m[2]):
                table[m[0].capitalize()] = (float(m[1]), float(m[2]))
    return table


# ---------------------------------------------------------------------------------------------------------------
class ChauffeEau(Routine):
    """Brique « surplus solaire » appliquée au chauffe-eau (2,2 kW), et chauffe des heures creuses.

    - Seuil économique (décision de Grégory, 04/12/2026, pas de revente du surplus) : chauffer le jour évite d'acheter
      la même énergie la nuit suivante au prix des heures creuses. Marche en heures pleines si le surplus (export) tenu
      3 min atteint P × (1 − (1 − marge) × HC / HP) — P puissance mesurée du ballon, HC prix des heures creuses de la
      couleur du jour, HP prix actuel, marge de sécurité réglable (25 %). Arrêt (seulement si c'est la routine qui l'a
      allumé, toujours automatique) quand la chauffe ne rapporte plus rien : import > P × HC / HP pendant 3 min (après
      10 min de marche) ou ballon chaud.
    - Jour rouge : jamais de chauffe au soleil, même avec du surplus (Grégory, 04/12/2026) ; la chauffe de nuit en
      heures creuses reste.
    - Journée généreuse (soleil restant prévu ≥ 2 × l'énergie que le ballon a prise la nuit précédente) : on attend le
      gros surplus (import ≤ 300 W) pour ne pas remplir le ballon trop tôt avec du courant acheté.
    - Heures creuses (option b de Grégory, 30/11/2026 : remplace le programme Tuya 22 h → 6 h, à supprimer dans l'appli
      du fabricant) : mis en marche au début des heures creuses, une fois par nuit, toujours automatique (« jamais sans
      eau chaude ») ; jamais pendant un délestage (attend sa fin) ; arrêté à la fin des heures creuses s'il a été allumé
      par la routine. Déjà allumé (programme encore là) : rien à faire.
    - Garde-fous : démarrages par jour, 10 min d'arrêt minimal, jamais pendant un délestage, pas de relance si le ballon
      a été trouvé chaud depuis moins de 3 h.
    """

    id, nom, niveau = "chauffe_eau", "Chauffe-eau au soleil", "optimisation"
    mode_entite = "input_select.strategie_chauffe_eau"
    reglages = {
        "marge": ("input_number.chauffe_eau_marge_economique", 25.0),
        "demarrages_max": ("input_number.chauffe_eau_demarrages_max_par_jour", 4.0),
    }
    DUREE_CONFIRMATION = timedelta(minutes=3)
    MARCHE_MINIMALE = timedelta(minutes=10)
    ARRET_MINIMAL = timedelta(minutes=10)
    CHAUD_RECENT = timedelta(hours=3)
    SEUIL_CHAUD_W = 50
    IMPORT_GENEREUX_W = 300        # journée généreuse : on attend le gros surplus
    BESOIN_DEFAUT_KWH = 5.0        # énergie prise par le ballon la nuit, tant qu'elle n'a pas été mesurée
    PREVISION_RESTANTE = "sensor.prevision_solaire_maison_restant_aujourdhui"
    PRIX_ACTUEL = "sensor.prix_electricite_tempo"

    def prix(self, obs):
        """(HC de la nuit qui suit, HP actuel) en €/kWh, selon la couleur du jour. HP lu en direct s'il est publié."""
        table = tarifs_tempo(self.opt.get("tarifs_tempo"))
        hc, hp = table.get(obs.get("tempo")) or table["Bleu"]
        if not obs["heures_creuses"]:
            hp = _nombre(((obs["etats"].get(self.PRIX_ACTUEL) or {}).get("state"))) or hp
        return hc, hp

    def seuils(self, obs, mem, reg):
        """Seuils du moment : surplus pour démarrer, import maximal avant arrêt, et le pourquoi."""
        p = float(mem.get("puissance_ballon", 2200))
        hc, hp = self.prix(obs)
        ratio = min(1.0, hc / hp) if hp else 1.0
        marge = min(max(float(reg.get("marge", 25)), 0.0), 90.0) / 100
        marche, import_max = p * (1 - (1 - marge) * ratio), p * ratio
        restant = _nombre((obs["etats"].get(self.PREVISION_RESTANTE) or {}).get("state"))
        besoin = float(mem.get("besoin_kwh") or self.BESOIN_DEFAUT_KWH)
        genereux = restant is not None and restant >= 2 * besoin
        if genereux:
            marche, import_max = max(marche, p - self.IMPORT_GENEREUX_W), min(import_max, self.IMPORT_GENEREUX_W + 200)
        return {"marche": round(marche), "import_max": round(import_max), "genereux": genereux, "hc": hc, "hp": hp,
                "restant_kwh": restant, "besoin_kwh": round(besoin, 1)}

    def appareils(self):
        return [self.opt["chauffe_eau_interrupteur"]]

    def programmations_prevues(self):
        """Plus de programme voulu à côté : la routine chauffe elle-même en heures creuses (30/11/2026)."""
        return []

    def observer(self, obs):
        e, o = obs["etats"], self.opt
        etat = lambda x: (e.get(x) or {}).get("state")  # noqa: E731
        return {"allume": etat(o["chauffe_eau_interrupteur"]) == "on",
                "p_ballon": _nombre(etat(o["chauffe_eau_puissance"])),
                "p_reseau": _nombre(etat(o["puissance_reseau"])),
                "disponible": etat(o["chauffe_eau_interrupteur"]) not in (None, "unavailable", "unknown")}

    def decider(self, obs, mem, reg, maintenant):
        o = self.observer(obs)
        if not o["disponible"] or o["p_reseau"] is None:
            return []
        d, ent = [], self.opt["chauffe_eau_interrupteur"]
        allume, p_reseau, p_ballon = o["allume"], o["p_reseau"], o["p_ballon"]
        mode = reg.get("mode", "Me proposer")
        marche = lambda t, c: self._decision(mode, c, t, [{"service": "switch.turn_on", "entite": ent}],  # noqa: E731
                                             [{"service": "switch.turn_off", "entite": ent}], prendre=[ent])
        arret = lambda t: self._decision(mode, "ce_arret", t, [{"service": "switch.turn_off", "entite": ent}],  # noqa: E731
                                         [{"service": "switch.turn_on", "entite": ent}], auto=True, liberer=[ent])
        jour = maintenant.date().isoformat()
        if mem.get("jour") != jour:
            mem["jour"], mem["demarrages"] = jour, 0
        if allume and p_ballon is not None and p_ballon > 1000:
            mem["puissance_ballon"] = round(p_ballon)
        coupe = allume and p_ballon is not None and p_ballon < self.SEUIL_CHAUD_W
        if _depuis(mem, "_coupe_depuis", coupe, maintenant) >= timedelta(minutes=2):
            if not mem.get("chaud_le") or _date(mem, "chaud_le") < maintenant - timedelta(minutes=30):
                d.append({"type": "noter", "routine": self.id, "texte": "Ballon d'eau chaude à température"})
            mem["chaud_le"] = maintenant.isoformat()

        # Énergie prise par le ballon pendant les heures creuses (besoin de la nuit, sert à juger la journée généreuse)
        precedent = _date(mem, "_mesure_le")
        mem["_mesure_le"] = maintenant.isoformat()
        if obs["heures_creuses"]:
            if precedent and allume and p_ballon:
                pas = min((maintenant - precedent).total_seconds(), 120)
                mem["_hc_kwh"] = mem.get("_hc_kwh", 0) + p_ballon * pas / 3_600_000
        elif "_hc_kwh" in mem:
            kwh = mem.pop("_hc_kwh")
            if kwh >= 0.3:
                mem["besoin_kwh"] = round(kwh, 2)

        bloque = obs["delestage_en_cours"] or obs["jour_rouge_actif"]
        rouge_hp = obs["tempo"] == "Rouge" and not obs["heures_creuses"]
        rouge = obs["tempo"] == "Rouge"    # un jour rouge, même avec du soleil, on ne joue pas au surplus (Grégory, 04/12/2026)
        s = self.seuils(obs, mem, reg)
        mem["seuils"] = {k: s[k] for k in ("marche", "import_max", "genereux")}

        # 1. Chauffe solaire lancée par la routine : surveiller et arrêter
        if mem.get("solaire"):
            if not allume or obs["heures_creuses"] or bloque or mode == "Désactivé":
                mem["solaire"] = False
                if allume and mode == "Désactivé" and not obs["heures_creuses"] and not bloque:
                    d.append(arret("Chauffe-eau arrêté : routine désactivée"))
                else:
                    d.append({"type": "liberer", "routine": self.id, "liberer": [ent]})
                return d
            depuis_marche = maintenant - _date(mem, "solaire_depuis")
            trop = _depuis(mem, "_import_depuis", p_reseau > s["import_max"], maintenant) >= self.DUREE_CONFIRMATION
            chaud = mem.get("chaud_le") and _date(mem, "chaud_le") >= _date(mem, "solaire_depuis")
            if rouge_hp:
                d.append(arret("Chauffe-eau arrêté : jour rouge, pas de chauffe au soleil"))
            elif chaud or (trop and depuis_marche >= self.MARCHE_MINIMALE):
                d.append(arret("Chauffe-eau arrêté : " + ("eau chaude" if chaud else f"plus rentable (import {round(p_reseau)} W, limite {s['import_max']} W)")))
            return d

        if mode == "Désactivé":
            mem.pop("_surplus_depuis", None)
            return d + self._retirer("ce_solaire", "ce_garantie")

        # 2. Heures creuses : la routine chauffe le ballon (une fois par nuit ; la nuit de 22 h → 6 h porte la date du soir)
        if obs["heures_creuses"]:
            mem.pop("_surplus_depuis", None)
            nuit = (maintenant - timedelta(hours=12)).date().isoformat()
            if mem.get("hc_nuit") != nuit:
                if allume:
                    mem["hc_nuit"] = nuit   # déjà en marche (programme du fabricant encore là, ou geste) : rien à faire
                elif not bloque:
                    d.append(self._decision(mode, "ce_hc", "Heures creuses : chauffe-eau en marche", [{"service": "switch.turn_on", "entite": ent}],
                                            [{"service": "switch.turn_off", "entite": ent}], auto=True, prendre=[ent], nuit=nuit))
            return d + self._retirer("ce_solaire", "ce_garantie")
        # Fin des heures creuses : arrêt s'il a été allumé par la routine (jamais de chauffe en heures pleines sans soleil)
        if mem.pop("hc_marche", False):
            d.append(arret("Fin des heures creuses : chauffe-eau arrêté") if allume else {"type": "liberer", "routine": self.id, "liberer": [ent]})
            return d

        # 3. Surplus solaire en heures pleines
        seuil = s["marche"]
        chaud_recent = mem.get("chaud_le") and _date(mem, "chaud_le") > maintenant - self.CHAUD_RECENT
        arret_recent = mem.get("arret_le") and _date(mem, "arret_le") > maintenant - self.ARRET_MINIMAL
        possible = (not allume and not bloque and not rouge and not chaud_recent and not arret_recent and not self.en_retrait(mem, maintenant)
                    and mem.get("demarrages", 0) < int(reg.get("demarrages_max", 4)))
        surplus = -p_reseau
        if possible and _depuis(mem, "_surplus_depuis", surplus >= seuil, maintenant) >= self.DUREE_CONFIRMATION:
            pourquoi = "journée généreuse, on attend le gros surplus" if s["genereux"] else f"marge {round(float(reg.get('marge', 25)))} %"
            d.append(marche(f"Surplus solaire de {round(surplus)} W (rentable dès {seuil} W, jour {obs.get('tempo') or '?'}, "
                            f"{pourquoi}) : chauffe-eau en marche", "ce_solaire"))
        elif not possible or surplus < seuil:
            if not possible:
                mem.pop("_surplus_depuis", None)
            d += self._retirer("ce_solaire")
        return d

    def executee(self, decision, mem, maintenant):
        cle = decision.get("cle")
        if cle == "ce_solaire":
            mem.update(solaire=True, solaire_depuis=maintenant.isoformat(), demarrages=mem.get("demarrages", 0) + 1)
            mem.pop("_import_depuis", None)
        elif cle == "ce_arret":
            mem.update(solaire=False, arret_le=maintenant.isoformat())
            mem.pop("_import_depuis", None)
        elif cle == "ce_hc":
            mem.update(hc_nuit=decision.get("nuit"), hc_marche=True)

    def annulee(self, decision, mem, maintenant):
        super().annulee(decision, mem, maintenant)
        mem["solaire"] = False

    def resume(self, mem):
        return {"en_cours": bool(mem.get("solaire")), "demarrages_du_jour": mem.get("demarrages", 0), "eau_chaude_le": mem.get("chaud_le"),
                "seuils": mem.get("seuils"), "besoin_nuit_kwh": mem.get("besoin_kwh")}


# ---------------------------------------------------------------------------------------------------------------
class Presence(Routine):
    """Brique « présence et absence » appliquée à la PAC (décisions de Grégory, 30/11/2026).

    Présence = un des téléphones cochés dans GM Home (input_text.telephones_presence) est sur le Wi-Fi de la Freebox.
    - Maison vide depuis « délai » (30 min) : photo des réglages des zones de la PAC qui chauffent, puis consigne
      « absence courte » (16 °C). Jamais pendant un jour rouge en cours (la PAC est déjà coupée) : la routine attend
      la fin du délestage, puis agit si la maison est toujours vide.
    - Maison vide depuis « absence longue » (12 h) : mode Absence de la PAC (hors-gel, réglé dans la PAC : 10 °C).
    - Retour de quelqu'un : hors-gel retiré, réglages de la photo remis — toujours automatique (le confort ne se
      propose pas) ; un jour rouge en cours, les réglages attendent la fin du délestage.
    - Mode Location : la routine ne fait rien (et remet tout si elle avait agi).
    Téléphones inconnus ou intégration Freebox en panne : aucune décision.
    """

    id, nom, niveau = "presence", "Présence et absence", "presence"
    mode_entite = "input_select.strategie_presence"
    reglages = {
        "delai_min": ("input_number.absence_delai_minutes", 30.0),
        "courte": ("input_number.temperature_absence_courte", 16.0),
        "longue_h": ("input_number.absence_longue_heures", 12.0),
    }
    # Plage de nuit (02/12/2026) : un téléphone qui quitte le Wi-Fi la nuit (veille, batterie vide) ne compte pas comme un départ
    NUIT = ("input_datetime.presence_nuit_debut", "input_datetime.presence_nuit_fin")
    # Absence déclarée (« je pars » / « je suis rentré », micro de GM Home ou Hector — décision de Grégory, 03/12/2026)
    DECLARATION = "input_boolean.absence_declaree"
    ANNULATION = timedelta(minutes=15)   # « je pars » mais un téléphone toujours à la maison 15 min après : annulé
    RETOUR_DECLARE = timedelta(hours=12)  # « je suis rentré » : présent 12 h même si aucun téléphone ne se reconnecte

    def indicateurs(self):
        return [self.DECLARATION]

    def _declaration(self, etats, mem, maintenant):
        """'parti' (avec l'heure), 'rentre' (« je suis rentré » depuis moins de 12 h) ou None."""
        s = etats.get(self.DECLARATION) or {}
        etat, depuis = s.get("state"), s.get("last_changed")
        try:
            depuis = datetime.fromisoformat(depuis) if depuis else maintenant
        except ValueError:
            depuis = maintenant
        prec, mem["declaration_prec"] = mem.get("declaration_prec"), etat
        if etat == "on":
            mem.pop("rentre_le", None)
            return "parti", depuis
        mem.pop("declare_vu_parti", None)
        if prec == "on" and etat == "off" and not mem.pop("fin_auto", False):
            mem["rentre_le"] = maintenant.isoformat()   # « je suis rentré » dit par Grégory
        if mem.get("rentre_le") and maintenant - datetime.fromisoformat(mem["rentre_le"]) < self.RETOUR_DECLARE:
            return "rentre", None
        mem.pop("rentre_le", None)
        return None, None
    TELEPHONES = "input_text.telephones_presence"
    LOCATION = "input_boolean.mode_location"

    def appareils(self):
        return list(self.opt["zones_pac"]) + [self.opt["pac_absence"]]

    def _telephones(self, etats):
        ids = [x for x in str((etats.get(self.TELEPHONES) or {}).get("state") or "").split(",") if x.startswith("device_tracker.")]
        return {i: (etats.get(i) or {}).get("state") for i in ids}

    def _restaurer(self, mem, avec_zones=True):
        etapes = []
        if mem.get("horsgel"):
            etapes.append({"service": "switch.turn_off", "entite": self.opt["pac_absence"]})
        if avec_zones:
            for z, p in (mem.get("photo") or {}).items():
                etapes += restaurer_appareil(z, p)
        return etapes

    def decider(self, obs, mem, reg, maintenant):
        etats, mode = obs["etats"], reg.get("mode", "Me proposer")
        tels = self._telephones(etats)
        location = (etats.get(self.LOCATION) or {}).get("state") == "on"
        rouge = obs["jour_rouge_actif"]
        mem["telephones"] = {"coches": len(tels), "presents": sum(1 for s in tels.values() if s == "home")}

        def retour(texte, avec_zones=True):
            etapes = self._restaurer(mem, avec_zones)
            liberer = list(self.opt["zones_pac"]) + [self.opt["pac_absence"]] if avec_zones else [self.opt["pac_absence"]]
            return self._decision(mode, "pr_retour", texte, etapes, None, auto=True, liberer=liberer,
                                  zones=avec_zones) if etapes else {"type": "liberer", "routine": self.id, "liberer": liberer, "cle": "pr_retour", "zones": avec_zones}

        a_agi = mem.get("baisse") or mem.get("horsgel")
        if mode == "Désactivé" or location or not tels:
            mem.pop("_absent", None)
            d = self._retirer("pr_baisse", "pr_horsgel")
            if a_agi:
                raison = "location" if location else "routine désactivée" if mode == "Désactivé" else "plus aucun téléphone coché"
                d.append(retour(f"Chauffage remis comme avant l'absence ({raison})", avec_zones=not rouge or not mem.get("baisse")))
            return d
        if any(s not in ("home", "not_home") for s in tels.values()):
            return []  # téléphone inconnu ou Freebox en panne : on ne décide rien
        absent = all(s == "not_home" for s in tels.values())
        declaration, declare_le = self._declaration(etats, mem, maintenant)
        fin_declaration = []
        if declaration == "parti":
            fin = lambda texte: {"type": "agir", "routine": self.id, "cle": "declaration_fin", "texte": texte,  # noqa: E731
                                 "etapes": [{"service": "input_boolean.turn_off", "entite": self.DECLARATION}], "inverse": None}
            if absent:
                mem["declare_vu_parti"] = True
            elif mem.get("declare_vu_parti"):
                fin_declaration.append(fin("Téléphone revenu à la maison : absence déclarée terminée"))
            elif maintenant - declare_le >= self.ANNULATION:
                fin_declaration.append(fin("« Je pars » annulé : un téléphone est toujours à la maison 15 min après"))
            else:
                absent = True   # le temps de sortir : le téléphone est encore sur le Wi-Fi
            if absent and not mem.get("_absent"):   # départ déclaré : pas d'attente du délai
                mem["_absent"] = (maintenant - timedelta(minutes=reg.get("delai_min", 30))).isoformat()
        elif declaration == "rentre":
            absent = False
        if absent and not mem.get("_absent") and declaration != "parti" and self._la_nuit(etats, maintenant):
            absent = False  # départ « de nuit » : pas compté (une absence commencée avant la nuit, elle, continue)
        duree = _depuis(mem, "_absent", absent, maintenant)
        # Alertes de départ et de retour pour Hector (journal : « depart » / « retour »), même sans action
        if not absent and mem.get("depart_le"):
            depuis = maintenant - datetime.fromisoformat(mem.pop("depart_le"))
            h, mn = int(depuis.total_seconds() // 3600), int(depuis.total_seconds() % 3600 // 60)
            retour_note = {"type": "noter", "routine": self.id, "cle": "retour",
                           "texte": f"Retour à la maison (absence de {f'{h} h ' if h else ''}{mn} min depuis le départ constaté)"}
        else:
            retour_note = None
        if not absent:
            d = fin_declaration + self._retirer("pr_baisse", "pr_horsgel") + ([retour_note] if retour_note else [])
            if mem.get("horsgel") or (mem.get("baisse") and not rouge):
                d.append(retour("Retour à la maison : chauffage remis comme avant l'absence", avec_zones=not rouge))
            return d
        d = []
        if duree < timedelta(minutes=reg.get("delai_min", 30)) or self.en_retrait(mem, maintenant):
            return self._retirer("pr_baisse", "pr_horsgel")
        courte = max(16.0, float(reg.get("courte", 16)))
        if mem.get("baisse") and not rouge:
            d += maintenir(self, etats, mem, maintenant, obs.get("duree_derogation_h", 2))
        if not mem.get("baisse") and not rouge:
            photo, etapes, cibles = {}, [], {}
            for z in self.opt["zones_pac"]:
                s = etats.get(z) or {}
                a = s.get("attributes") or {}
                if s.get("state") in ("heat", "auto"):
                    photo[z] = photo_appareil(etats, z)
                    if a.get("temperature") is None or float(a["temperature"]) > courte or photo[z].get("prog") == "on":
                        etapes += etapes_consigne(etats, z, courte)
                        cibles[z] = {"hvac": s["state"], "temp": courte}
            photo = {z: p for z, p in photo.items() if z in cibles}
            if etapes:
                inverse = self._restaurer({"photo": photo})
                d.append(self._decision(mode, "pr_baisse", f"Maison vide depuis {int(duree.total_seconds() // 60)} min : chauffage à {courte:g} °C",
                                        etapes, inverse, prendre=list(photo), photo=photo, cibles=cibles))
        if not mem.get("depart_le"):
            mem["depart_le"] = maintenant.isoformat()
            baisse = next((x for x in d if x.get("cle") == "pr_baisse"), None)
            chauffe = [z for z in self.opt["zones_pac"] if (etats.get(z) or {}).get("state") in ("heat", "auto")]
            suite = ("chauffage baissé à " + f"{courte:g} °C" if baisse and baisse["type"] == "agir" else
                     "baisse du chauffage proposée (mode Me proposer)" if baisse else
                     "déjà en absence" if mem.get("baisse") else
                     "jour rouge : chauffage déjà coupé" if rouge else
                     "rien à baisser (zones de la PAC à l'arrêt)" if not chauffe else "consignes déjà basses")
            d.append({"type": "noter", "routine": self.id, "cle": "depart",
                      "texte": (f"Départ déclaré (« je pars ») : {suite}" if declaration == "parti"
                                else f"Maison vide depuis {int(duree.total_seconds() // 60)} min : {suite}")})
        if not mem.get("horsgel") and duree >= timedelta(hours=reg.get("longue_h", 12)):
            pa = self.opt["pac_absence"]
            if (etats.get(pa) or {}).get("state") == "off":
                d.append(self._decision(mode, "pr_horsgel", f"Maison vide depuis plus de {reg.get('longue_h', 12):g} h : PAC en hors-gel",
                                        [{"service": "switch.turn_on", "entite": pa}], [{"service": "switch.turn_off", "entite": pa}], prendre=[pa]))
        return d

    def _la_nuit(self, etats, maintenant):
        try:
            de, a = ((etats.get(x) or {}).get("state") or "" for x in self.NUIT)
            m = maintenant.hour * 60 + maintenant.minute
            d0 = int(de[:2]) * 60 + int(de[3:5]); a0 = int(a[:2]) * 60 + int(a[3:5])
        except (ValueError, TypeError):
            return False  # plage non réglée : pas de plage de nuit
        return d0 <= m < a0 if d0 < a0 else (m >= d0 or m < a0)

    def executee(self, decision, mem, maintenant):
        cle = decision.get("cle")
        self.noter_action(decision, mem, maintenant)
        if cle == "declaration_fin":
            mem["fin_auto"] = True
            mem.pop("declare_vu_parti", None)
        if cle == "pr_baisse":
            mem.update(baisse=True, photo=decision.get("photo") or {}, cibles=decision.get("cibles") or {}, gestes={})
        elif cle == "pr_horsgel":
            mem["horsgel"] = True
        elif cle == "pr_retour":
            mem["horsgel"] = False
            if decision.get("zones", True):
                mem.update(baisse=False, photo={}, cibles={}, gestes={})

    def annulee(self, decision, mem, maintenant):
        super().annulee(decision, mem, maintenant)
        if decision.get("cle") == "pr_baisse":
            mem.update(baisse=False, photo={}, cibles={}, gestes={})
        elif decision.get("cle") == "pr_horsgel":
            mem["horsgel"] = False

    def resume(self, mem):
        return {"en_cours": bool(mem.get("baisse") or mem.get("horsgel")), "absence_courte": bool(mem.get("baisse")),
                "hors_gel": bool(mem.get("horsgel")), "absent_depuis": mem.get("_absent"), "telephones": mem.get("telephones")}


# ---------------------------------------------------------------------------------------------------------------
# Routines qui tournent ailleurs (automatisations Home Assistant du 29/11/2026) : connues pour l'analyse des chocs
JOUR_ROUGE = ["climate.maison_room_0_climatisation", "climate.maison_room_1_climatisation", "climate.maison_room_2_climatisation",
              "climate.maison_room_3_climatisation", "climate.chambre_apolline", "switch.radiateur_ninon_sonoff_10011fed13",
              "switch.radiateur_margaux_interrupteur", "switch.chauffage_sonoff_1000a9271b", "switch.chauffe_eau_interrupteur_1"]


def externes(etats) -> list:
    ordre = ",".join((etats.get(f"input_text.ordre_de_delestage_{i}") or {}).get("state") or "" for i in (1, 2, 3))
    return [{"id": "jour_rouge", "nom": "Jour rouge", "priorite": priorite_de("delestage", "jour_rouge"), "appareils": JOUR_ROUGE},
            {"id": "puissance_maximale", "nom": "Puissance maximale", "priorite": priorite_de("delestage", "puissance_maximale"),
             "appareils": [x.strip() for x in ordre.split(",") if "." in x]}]


def programmations_observees(lignes, jours_min=3) -> list:
    """Programmations extérieures (eWeLink, Smart Life, Alexa…) retrouvées dans le carnet de bord de Home Assistant :
    un même changement d'état, à 10 min près, au moins `jours_min` jours différents, sans geste ni automatisation de
    Home Assistant derrière (ni utilisateur, ni événement, ni domaine dans le contexte ; GM Pilote agit avec l'identité
    de l'extension, donc n'apparaît pas). Les programmations restent invisibles autrement : elles vivent dans le nuage
    des fabricants."""
    par_cle = {}
    for x in lignes:
        e, etat = x.get("entity_id") or "", x.get("state")
        if e.split(".")[0] not in ("switch", "cover", "light", "climate") or etat not in ("on", "off", "open", "closed", "heat", "auto"):
            continue
        if x.get("context_user_id") or x.get("context_event_type") or x.get("context_domain"):
            continue
        try:
            t = datetime.fromisoformat(x["when"]).astimezone(FUSEAU)
        except (KeyError, ValueError):
            continue
        par_cle.setdefault((e, etat), {"nom": x.get("name") or e, "evts": []})["evts"].append((t.hour * 60 + t.minute, t.date()))
    res = []
    for (e, etat), g in par_cle.items():
        groupe = []
        for minute, jour in sorted(g["evts"]) + [(10 ** 6, None)]:  # regroupe les heures à 10 min près
            if groupe and minute - groupe[-1][0] > 10:
                jours = {j for _, j in groupe}
                if len(jours) >= jours_min:
                    m = groupe[len(groupe) // 2][0]
                    res.append({"entite": e, "nom": g["nom"], "etat": etat, "heure": f"{m // 60:02d}:{m % 60:02d}", "jours": len(jours)})
                groupe = []
            groupe.append((minute, jour))
    return sorted(res, key=lambda p: (p["nom"], p["heure"]))


def analyser_chocs(routines, etats, programmations=(), remplacees=frozenset()) -> list:
    """Chocs possibles : deux pilotes pour le même appareil. Le plus prioritaire l'emporte ; à égalité, ou face à une
    programmation extérieure (sans priorité connue), le choc est « à trancher »."""
    # Une automatisation reprise par une fiche en service n'est plus comptée (sinon elle se heurterait à sa propre fiche) ;
    # une fiche désactivée n'est pas un pilote.
    actives = [r for r in routines if not (getattr(r, "fiche", None) and r.fiche.get("mode") == "Désactivé")]
    fiches = [{"id": r.id, "nom": r.nom, "priorite": r.priorite, "appareils": r.appareils(), "prevues": r.programmations_prevues()}
              for r in actives] + [x for x in externes(etats) if x["id"] not in remplacees]
    par_appareil = {}
    for p in programmations:
        par_appareil.setdefault(p["entite"], {"id": f"programmation:{p['entite']}", "nom": f"Programmation « {p['nom']} »",
                                              "priorite": None, "appareils": [p["entite"]], "exterieure": True})
    fiches += list(par_appareil.values())
    chocs = []
    for i, a in enumerate(fiches):
        for b in fiches[i + 1:]:
            communs = sorted(set(a["appareils"]) & set(b["appareils"]))
            if not communs:
                continue
            pa, pb = a["priorite"], b["priorite"]
            gagnant = None if pa is None or pb is None else a if pa < pb else b if pb < pa else None
            prevu = (b.get("exterieure") and set(communs) <= set(a.get("prevues", []))) or \
                    (a.get("exterieure") and set(communs) <= set(b.get("prevues", [])))
            chocs.append({"routines": [a["id"], b["id"]], "noms": [a["nom"], b["nom"]], "appareils": communs,
                          "gagnant": gagnant["id"] if gagnant else None, "prevu": bool(prevu),
                          "exterieur": bool(a.get("exterieure") or b.get("exterieure"))})
    return chocs


def creer_routines(options) -> list:
    return [Presence(options), ChauffeEau(options)]
