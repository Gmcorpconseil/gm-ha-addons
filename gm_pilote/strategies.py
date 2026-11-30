"""Stratégies de GM Pilote : calculs déterministes, sans réseau, testés (tests/test_pilote.py).

Une stratégie reçoit les observations du moment (`obs`), sa mémoire (`mem`, gardée sur disque), ses réglages
(`reg`, lus dans Home Assistant) et l'heure (`maintenant`, datetime avec fuseau). Elle renvoie une liste de
décisions :
  {"type": "agir" | "proposer" | "retirer" | "noter", "strategie", "cle", "texte",
   "service": "switch.turn_on", "entite": "switch.x", "inverse": "switch.turn_off"}
- agir     : mode Automatique (la stratégie réglée par Grégory vaut validation, règle commune 4) ;
- proposer : mode Me proposer, carte de confirmation dans GM Home (valable `DUREE_PROPOSITION`) ;
- retirer  : la proposition `cle` n'a plus lieu d'être ;
- noter    : simple ligne de journal.
Après exécution d'une décision, `executee()` met la mémoire à jour.
"""
from datetime import datetime, timedelta

MODES = ("Automatique", "Me proposer", "Désactivé")
DUREE_PROPOSITION = timedelta(minutes=15)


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


class ChauffeEau:
    """Chauffe-eau (2,2 kW, programme Tuya 22 h → 6 h gardé comme filet de sécurité).

    - Surplus solaire : en heures pleines, si la maison renvoie au réseau assez de courant pour que la chauffe
      n'importe pas plus que « import accepté », pendant 3 min → marche. Arrêt (seulement si c'est l'agent qui
      l'a allumé) quand l'import dépasse ce seuil pendant 3 min (après 10 min de marche ; tout de suite un jour
      rouge), ou quand le ballon est chaud (puissance nulle alors que l'interrupteur est sur marche).
    - Garantie « jamais sans eau chaude » : 15 à 30 min après le début des heures creuses, si le chauffe-eau est
      arrêté (programme Tuya absent, restauration d'un délestage…), il est remis en marche.
    - Garde-fous : nombre de démarrages par jour, 10 min d'arrêt entre deux démarrages, jamais pendant un
      délestage (puissance maximale ou jour rouge), pas de relance si le ballon a été trouvé chaud depuis moins de 3 h.
    """

    id = "chauffe_eau"
    nom = "Chauffe-eau"
    mode_entite = "input_select.strategie_chauffe_eau"
    reglages = {
        "import_accepte": ("input_number.chauffe_eau_import_accepte", 500.0),
        "demarrages_max": ("input_number.chauffe_eau_demarrages_max_par_jour", 4.0),
    }
    DUREE_CONFIRMATION = timedelta(minutes=3)
    MARCHE_MINIMALE = timedelta(minutes=10)
    ARRET_MINIMAL = timedelta(minutes=10)
    CHAUD_RECENT = timedelta(hours=3)
    SEUIL_CHAUD_W = 50
    MARGE_W = 200

    def decider(self, obs: dict, mem: dict, reg: dict, maintenant: datetime) -> list:
        d = []
        entite = obs["entite"]
        allume = obs["chauffe_eau_on"]
        p_reseau = obs["puissance_reseau"]
        p_ballon = obs["chauffe_eau_puissance"]
        mode = reg.get("mode", "Me proposer")
        jour = maintenant.date().isoformat()
        if mem.get("jour") != jour:
            mem["jour"], mem["demarrages"] = jour, 0

        if allume and p_ballon is not None and p_ballon > 1000:
            mem["puissance_ballon"] = round(p_ballon)
        # Ballon chaud : interrupteur sur marche mais le thermostat du ballon a coupé
        froid_coupe = allume and p_ballon is not None and p_ballon < self.SEUIL_CHAUD_W
        if _depuis(mem, "_coupe_depuis", froid_coupe, maintenant) >= timedelta(minutes=2):
            if not mem.get("chaud_le") or _date(mem, "chaud_le") < maintenant - timedelta(minutes=30):
                d.append({"type": "noter", "strategie": self.id, "texte": "Ballon d'eau chaude à température"})
            mem["chaud_le"] = maintenant.isoformat()

        def action(service, inverse, texte, cle):
            return {"type": "agir" if mode == "Automatique" else "proposer", "strategie": self.id, "cle": cle,
                    "texte": texte, "service": service, "entite": entite, "inverse": inverse}

        bloque = obs["delestage_en_cours"] or obs["jour_rouge_actif"]
        rouge_hp = obs["tempo"] == "Rouge" and not obs["heures_creuses"]
        import_accepte = 100.0 if rouge_hp else float(reg.get("import_accepte", 500))

        # 1. Chauffe solaire lancée par l'agent : surveiller et arrêter
        if mem.get("solaire"):
            if not allume or obs["heures_creuses"] or bloque or mode == "Désactivé":
                mem["solaire"] = False  # le relais est pris (programme des heures creuses, délestage, Grégory)
                if allume and mode == "Désactivé" and not obs["heures_creuses"] and not bloque:
                    d.append({**action("switch.turn_off", "switch.turn_on", "Chauffe-eau arrêté : stratégie désactivée",
                                       "ce_arret"), "type": "agir"})
                return d
            depuis_marche = maintenant - _date(mem, "solaire_depuis")
            trop_d_import = _depuis(mem, "_import_depuis", p_reseau > import_accepte, maintenant) >= self.DUREE_CONFIRMATION
            chaud = mem.get("chaud_le") and _date(mem, "chaud_le") >= _date(mem, "solaire_depuis")
            if chaud or (trop_d_import and (depuis_marche >= self.MARCHE_MINIMALE or rouge_hp)):
                raison = "eau chaude" if chaud else f"plus assez de soleil (import {round(p_reseau)} W)"
                # L'arrêt protège le budget : il est toujours automatique, même en mode « Me proposer »
                d.append({**action("switch.turn_off", "switch.turn_on", f"Chauffe-eau arrêté : {raison}", "ce_arret"),
                          "type": "agir"})
            return d

        if mode == "Désactivé":
            mem.pop("_surplus_depuis", None)
            return d + [{"type": "retirer", "strategie": self.id, "cle": "ce_solaire"},
                        {"type": "retirer", "strategie": self.id, "cle": "ce_garantie"}]

        # 2. Garantie heures creuses
        debut_hc = _depuis(mem, "_hc_depuis", obs["heures_creuses"], maintenant)
        if obs["heures_creuses"]:
            mem.pop("_surplus_depuis", None)
            if (timedelta(minutes=15) <= debut_hc <= timedelta(minutes=30) and not allume and not bloque
                    and mem.get("garantie_le") != jour):
                d.append(action("switch.turn_on", "switch.turn_off",
                                "Chauffe-eau arrêté en heures creuses : remis en marche (jamais sans eau chaude)", "ce_garantie"))
            elif allume or debut_hc > timedelta(minutes=30):
                d.append({"type": "retirer", "strategie": self.id, "cle": "ce_garantie"})
            return d + [{"type": "retirer", "strategie": self.id, "cle": "ce_solaire"}]

        # 3. Surplus solaire en heures pleines
        puissance = mem.get("puissance_ballon", 2200)
        seuil = puissance - import_accepte + self.MARGE_W  # export nécessaire avant de démarrer
        chaud_recent = mem.get("chaud_le") and _date(mem, "chaud_le") > maintenant - self.CHAUD_RECENT
        arret_recent = mem.get("arret_le") and _date(mem, "arret_le") > maintenant - self.ARRET_MINIMAL
        refus = mem.get("refus_jusqu") and _date(mem, "refus_jusqu") > maintenant
        possible = (not allume and not bloque and not chaud_recent and not arret_recent and not refus
                    and mem.get("demarrages", 0) < int(reg.get("demarrages_max", 4)))
        surplus = -p_reseau
        if possible and _depuis(mem, "_surplus_depuis", surplus >= seuil, maintenant) >= self.DUREE_CONFIRMATION:
            d.append(action("switch.turn_on", "switch.turn_off",
                            f"Surplus solaire de {round(surplus)} W : chauffe-eau en marche", "ce_solaire"))
        elif not possible or surplus < seuil:
            if not possible:
                mem.pop("_surplus_depuis", None)
            d.append({"type": "retirer", "strategie": self.id, "cle": "ce_solaire"})
        return d

    def executee(self, decision: dict, mem: dict, maintenant: datetime) -> None:
        cle = decision.get("cle")
        if cle == "ce_solaire":
            mem.update(solaire=True, solaire_depuis=maintenant.isoformat(), demarrages=mem.get("demarrages", 0) + 1)
            mem.pop("_import_depuis", None)
        elif cle == "ce_arret":
            mem.update(solaire=False, arret_le=maintenant.isoformat())
            mem.pop("_import_depuis", None)
        elif cle == "ce_garantie":
            mem["garantie_le"] = maintenant.date().isoformat()

    def annulee(self, decision: dict, mem: dict, maintenant: datetime) -> None:
        """Grégory a annulé une action : la stratégie se met en retrait une heure."""
        mem.update(solaire=False, refus_jusqu=(maintenant + timedelta(hours=1)).isoformat())

    def refusee(self, cle: str, mem: dict, maintenant: datetime) -> None:
        mem["refus_jusqu"] = (maintenant + timedelta(hours=1)).isoformat()


STRATEGIES = [ChauffeEau()]
