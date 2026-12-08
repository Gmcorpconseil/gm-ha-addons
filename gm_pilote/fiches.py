"""Fiches de routines (format : docs/FICHES_ROUTINES.md du dépôt gm-home) — calculs déterministes, testés.

Une fiche décrit une **situation** (`quand` + `seulement_si`) ; tant qu'elle dure, GM Pilote applique `faire` aux appareils
choisis par des **sélecteurs** (évalués à chaque fois), après avoir pris leur **photo** ; quand elle cesse, il les remet
comme avant (`a_la_fin`). Une fiche n'est jamais du code : elle est vérifiée (`verifier_fiche`) avant d'être acceptée.

Fiche de nuit en « Me proposer » : la proposition est faite **à l'avance** (dès que tout est réuni sauf l'horaire, au plus
20 h avant), valable jusqu'au début de la plage ; acceptée, la routine agira seule à l'heure dite.
"""
import re
from datetime import datetime, timedelta

from routines import GRACE, MODES, PRIORITES, Routine, _date, _depuis, _nombre, etapes_consigne, maintenir, photo_appareil, restaurer_appareil

JOURS = ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"]
TYPES = ("chauffage", "pac", "radiateur", "chauffe-eau", "volet", "eclairage", "prise", "piscine")
BRIQUES_SITUATION = ("horaire", "tempo", "presence", "location", "surplus", "prevision_solaire", "temperature", "etat",
                     "routine", "mode_maison", "mesure", "une_de")
BRIQUES_ACTION = ("allumer", "eteindre", "arreter_chauffage", "mode_chauffage", "consigne", "volet", "rappeler")
MODES_MAISON = ("occupee", "vide", "absence_longue", "location", "jour_rouge", "delestage")
ANTICIPATION = timedelta(hours=20)
ID_FICHE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
HEURE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
PRESETS_LIBRES = ("none", "override", None)


def type_appareil(entite: str, nom: str, piece: str | None, interdits=()) -> str | None:
    """Type d'un appareil pour les sélecteurs (aligné sur les thèmes de GM Home). None = jamais sélectionnable."""
    n, d = (nom or "").lower(), entite.split(".")[0]
    if entite.startswith(interdits) or "thermostat" in n or d not in ("climate", "switch", "cover", "light", "water_heater"):
        return None
    if re.search(r"panneau|onduleur|compteur|solaire", n):  # production et mesure : jamais coupées par une routine
        return None
    if (piece or "").lower() == "piscine" or "piscine" in n:
        return "piscine"
    if d == "climate":
        return "pac" if n.startswith("pac") else "radiateur"
    if d == "water_heater" or "chauffe-eau" in n or "chauffe_eau" in entite:
        return "chauffe-eau"
    if d == "cover":
        return "volet"
    if d == "light":
        return "eclairage"
    if re.search(r"radiateur|convecteur|chauffage", n) and not re.search(r"mode|s[ée]curit[ée]|enfant|voyant|led", n):
        return "radiateur"
    if re.search(r"\bprise\b|plug", n):
        return "prise"
    return None


def resoudre(selecteur: dict, inventaire: dict) -> list:
    """Appareils réellement désignés par un sélecteur (triés). `inventaire` : {entité: {nom, piece, etage, type}}."""
    sel = selecteur or {}
    if not any(sel.get(k) for k in ("type", "seulement", "pieces", "etage")):
        return []  # sélecteur vide : aucun appareil (jamais « tous »)
    if sel.get("seulement"):
        base = [e for e in sel["seulement"] if e in inventaire and inventaire[e].get("type")]
    else:
        voulu = sel.get("type")
        types = {"chauffage": {"pac", "radiateur"}}.get(voulu, {voulu} if voulu else None)
        base = [e for e, i in inventaire.items() if i.get("type") and (types is None or i["type"] in types)]
    if sel.get("pieces"):
        pieces = {p.lower() for p in sel["pieces"]}
        base = [e for e in base if (inventaire[e].get("piece") or "").lower() in pieces]
    if sel.get("etage"):
        base = [e for e in base if (inventaire[e].get("etage") or "").lower() == sel["etage"].lower()]
    sauf = set(sel.get("sauf") or [])
    return sorted(e for e in base if e not in sauf)


def _valeur(v, reg):
    """Remplace « {reglage} » par la valeur du réglage."""
    if isinstance(v, str) and v.startswith("{") and v.endswith("}"):
        return reg.get(v[1:-1])
    return v


def heure_fr(hhmm):
    """« 05:50 » → « 5 h 50 », « 02:00 » → « 2 h »."""
    h, m = str(hhmm).split(":")
    return f"{int(h)} h" + (f" {m}" if m != "00" else "")


def nombre_fr(v, signe=False):
    return (f"{float(v):+g}" if signe else f"{float(v):g}").replace(".", ",")


def _minutes(hhmm):
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


def plage(brique, reg, maintenant):
    """(dans la plage maintenant ?, début de la plage en cours ou de la prochaine)."""
    de, a = _minutes(_valeur(brique["de"], reg)), _minutes(_valeur(brique["a"], reg))
    jours = brique.get("jours") or JOURS
    for decalage in (-1, 0, 1, 2):
        jour = (maintenant + timedelta(days=decalage)).date()
        if JOURS[jour.weekday()] not in jours:
            continue
        debut = datetime(jour.year, jour.month, jour.day, de // 60, de % 60, tzinfo=maintenant.tzinfo)
        fin = debut + timedelta(minutes=(a - de) % 1440 or 1440)
        if debut <= maintenant < fin:
            return True, debut
        if debut > maintenant:
            return False, debut
    return False, None


def verifier_fiche(f: dict, interdits=()) -> list:
    """Raisons de refus (liste vide = fiche acceptable)."""
    r = []
    if not isinstance(f, dict):
        return ["fiche illisible"]
    if not ID_FICHE.match(str(f.get("id", ""))):
        r.append("identifiant invalide (minuscules, chiffres, _)")
    if not str(f.get("nom", "")).strip():
        r.append("nom manquant")
    if f.get("niveau") not in PRIORITES or f.get("niveau") == "garde-fous":
        r.append("niveau invalide")
    if f.get("mode") not in MODES:
        r.append("mode invalide")
    if f.get("a_la_fin", "remettre_comme_avant") not in ("remettre_comme_avant", "rien"):
        r.append("à la fin : remettre_comme_avant ou rien")
    for cle, x in (f.get("reglages") or {}).items():
        if not re.match(r"^[a-z][a-z0-9_]{0,39}$", cle):
            r.append(f"réglage {cle} : nom invalide")
        elif x.get("type") == "heure":
            if not HEURE.match(str(x.get("valeur"))):
                r.append(f"réglage {cle} : heure HH:MM attendue")
        elif _nombre(x.get("valeur")) is None:
            r.append(f"réglage {cle} : nombre attendu")

    def situations(liste, ou):
        for b in liste or []:
            if b.get("brique") not in BRIQUES_SITUATION:
                r.append(f"{ou} : brique inconnue {b.get('brique')}")
            elif b["brique"] == "une_de":
                situations(b.get("briques"), ou)
            elif b["brique"] == "horaire" and not all(HEURE.match(str(_valeur(b.get(k), {k2: v.get("valeur") for k2, v in (f.get("reglages") or {}).items()}) or "")) for k in ("de", "a")):
                r.append(f"{ou} : horaire HH:MM attendu")
            elif b["brique"] == "mode_maison" and b.get("est") not in MODES_MAISON:
                r.append(f"{ou} : mode de la maison inconnu")
            elif b["brique"] == "mesure" and (not re.match(r"^sensor\.[a-z0-9_]+$", str(b.get("capteur", "")))
                                              or (b.get("au_dessus") is None and b.get("sous") is None)):
                r.append(f"{ou} : mesure — capteur (sensor.…) et seuil (au_dessus ou sous) attendus")
    situations(f.get("quand"), "quand")
    situations(f.get("seulement_si"), "seulement si")
    if not f.get("quand"):
        r.append("quand : au moins une situation")
    for a in f.get("faire") or []:
        if a.get("brique") not in BRIQUES_ACTION:
            r.append(f"faire : brique inconnue {a.get('brique')}")
            continue
        sel = a.get("appareils") or {}
        if a["brique"] != "rappeler" and not sel:
            r.append(f"faire : {a['brique']} sans appareils")
        if sel.get("type") and sel["type"] not in TYPES:
            r.append(f"faire : type d'appareil inconnu {sel['type']}")
        if any(str(e).startswith(interdits) for e in (sel.get("seulement") or [])):
            r.append("faire : appareil interdit (serrure, alarme, thermostats de secours)")
    if not f.get("faire"):
        r.append("faire : au moins une action")
    if f.get("indicateur") and not re.match(r"^input_boolean\.[a-z0-9_]+$", str(f["indicateur"])):
        r.append("indicateur : un input_boolean attendu")
    return r


class FicheRoutine(Routine):
    """Routine décrite par une fiche."""

    def __init__(self, fiche: dict, options: dict, inventaire: dict):
        super().__init__(options)
        self.fiche, self.inventaire = fiche, inventaire
        self.id, self.nom, self.niveau = fiche["id"], fiche["nom"], fiche["niveau"]
        self.icone = fiche.get("icone") or "⚙️"

    # ---------- réglages et appareils ----------
    def valeurs(self):
        return {k: (v["valeur"] if v.get("type") == "heure" else _nombre(v["valeur"])) for k, v in (self.fiche.get("reglages") or {}).items()}

    def appareils(self):
        return sorted({e for a in self.fiche.get("faire") or [] for e in resoudre(a.get("appareils"), self.inventaire)})

    # ---------- situations ----------
    def _brique(self, b, obs, mem, reg, maintenant, i):
        e = obs["etats"]
        etat = lambda x: (e.get(x) or {}).get("state")  # noqa: E731
        t = b["brique"]
        if t == "une_de":
            return any(self._brique(x, obs, mem, reg, maintenant, f"{i}.{j}") for j, x in enumerate(b.get("briques") or []))
        if t == "horaire":
            return plage(b, reg, maintenant)[0]
        if t == "tempo":
            couleur = obs.get("tempo_demain") if b.get("jour") == "demain" else obs.get("tempo")
            ok = not b.get("couleur") or couleur == b["couleur"]
            periode = b.get("periode", "toute")
            return ok and (periode == "toute" or (periode == "heures_creuses") == bool(obs.get("heures_creuses")))
        if t == "presence":
            vide = (obs.get("presence") or {}).get("vide")
            if b.get("etat") == "vide":
                if not vide:
                    return False
                depuis = (obs.get("presence") or {}).get("depuis")
                return not b.get("depuis_min") or (depuis and maintenant - depuis >= timedelta(minutes=float(_valeur(b["depuis_min"], reg))))
            return not vide  # « occupée » : aussi quand on ne sait pas (aucun téléphone coché)
        if t == "location":
            return (etat("input_boolean.mode_location") == "on") == bool(b.get("active", True))
        if t == "surplus":   # jamais un jour rouge, même avec du soleil (Grégory, 04/12/2026)
            p = _nombre(etat(self.opt["puissance_reseau"]))
            ok = obs.get("tempo") != "Rouge" and p is not None and -p >= float(_valeur(b.get("minimum_w", 0), reg))
            return ok and _depuis(mem, f"_brique_{i}", ok, maintenant) >= timedelta(minutes=float(_valeur(b.get("depuis_min", 0), reg)))
        if t == "prevision_solaire":
            v = _nombre(etat(f"sensor.prevision_solaire_maison_{'demain' if b.get('jour') == 'demain' else 'aujourdhui'}"))
            return v is not None and v >= float(_valeur(b.get("minimum_kwh", 0), reg))
        if t == "temperature":
            v = obs.get("temperatures", {}).get(b.get("sonde"))
            if v is None:
                return False
            sous, dessus = _valeur(b.get("sous"), reg), _valeur(b.get("au_dessus"), reg)
            return (sous is None or v < float(sous)) and (dessus is None or v > float(dessus))
        if t == "etat":
            return etat(b.get("appareil")) == b.get("egal")
        if t == "mesure":  # un capteur numérique au-dessus / au-dessous d'une valeur (ex. dépense du jour > 9 €), depuis N min
            v = _nombre(etat(b.get("capteur")))
            sous, dessus = _valeur(b.get("sous"), reg), _valeur(b.get("au_dessus"), reg)
            ok = v is not None and (sous is None or v < float(sous)) and (dessus is None or v > float(dessus))
            return ok and _depuis(mem, f"_brique_{i}", ok, maintenant) >= timedelta(minutes=float(_valeur(b.get("depuis_min", 0), reg) or 0))
        if t == "routine":
            return (b.get("id") in obs.get("en_cours", set())) == bool(b.get("en_cours", True))
        if t == "mode_maison":
            return b.get("est") in obs.get("modes", set())
        return False

    def situation(self, obs, mem, reg, maintenant, sans_horaire=False):
        briques = [b for b in (self.fiche.get("quand") or []) + (self.fiche.get("seulement_si") or [])
                   if not (sans_horaire and b["brique"] == "horaire")]
        return all(self._brique(b, obs, mem, reg, maintenant, i) for i, b in enumerate(briques))

    def _horaire(self):
        return next((b for b in self.fiche.get("quand") or [] if b["brique"] == "horaire"), None)

    # ---------- actions ----------
    def _etapes(self, obs, reg):
        e, gf = obs["etats"], self.fiche.get("garde_fous") or {}
        pris = obs.get("pris_par_plus_prioritaire", lambda ent, prio: False)
        etapes, photo, rappels, cibles = [], {}, [], {}
        for a in self.fiche.get("faire") or []:
            if a["brique"] == "rappeler":
                rappels.append(str(a.get("message") or self.nom))
                continue
            for ent in resoudre(a.get("appareils"), self.inventaire):
                s = e.get(ent) or {}
                st, at, d = s.get("state"), s.get("attributes") or {}, ent.split(".")[0]
                if st in (None, "unavailable", "unknown") or pris(ent, self.priorite):
                    continue
                photo.setdefault(ent, photo_appareil(e, ent))
                b = a["brique"]
                if (b in ("eteindre", "arreter_chauffage") and st == "off") or (b == "allumer" and st == "on"):
                    continue  # déjà dans l'état voulu : ni action, ni photo (rien à remettre)
                if b in ("allumer", "eteindre") and d in ("switch", "light"):
                    etapes.append({"service": f"{d}.turn_{'on' if b == 'allumer' else 'off'}", "entite": ent})
                elif b == "arreter_chauffage":
                    etapes.append({"service": "climate.set_hvac_mode", "entite": ent, "donnees": {"hvac_mode": "off"}} if d == "climate"
                                  else {"service": f"{d}.turn_off", "entite": ent})
                    if d == "climate":
                        cibles[ent] = {"hvac": "off"}
                elif b == "mode_chauffage" and d == "climate":
                    mode = {"arret": "off", "chauffe": "heat", "auto": "auto"}.get(a.get("mode"), a.get("mode"))
                    etapes.append({"service": "climate.set_hvac_mode", "entite": ent, "donnees": {"hvac_mode": mode}})
                    cibles[ent] = {"hvac": mode}
                elif b == "consigne" and d == "climate" and st != "off":
                    actuelle = _nombre(at.get("temperature"))
                    if "ecart" in a:
                        if actuelle is None:
                            continue
                        cible = actuelle + float(_valeur(a["ecart"], reg))
                    else:
                        cible = _nombre(_valeur(a.get("valeur"), reg))
                    if cible is None:
                        continue
                    haut = min(float(_valeur(gf.get("consigne_maximale", 24), reg)), _nombre(at.get("max_temp")) or 30)
                    cible = round(max(_nombre(at.get("min_temp")) or 5, min(haut, cible)) * 2) / 2
                    if cible != actuelle or photo[ent].get("prog") == "on":
                        etapes += etapes_consigne(e, ent, cible)   # zone en programmation : d'abord en manuel
                        cibles[ent] = {"hvac": st, "temp": cible}
                elif b == "volet" and d == "cover":
                    pos = a.get("position")
                    if pos is not None:
                        etapes.append({"service": "cover.set_cover_position", "entite": ent, "donnees": {"position": int(pos)}})
                    else:
                        etapes.append({"service": "cover.open_cover" if a.get("action") == "ouvrir" else "cover.close_cover", "entite": ent})
        touches = {x["entite"] for x in etapes}
        self._cibles = {k: v for k, v in cibles.items() if k in touches}
        return etapes, {k: v for k, v in photo.items() if k in touches}, rappels

    def _garde_fou(self, obs, mem, reg, maintenant=None):
        """Pendant la situation : une pièce plus froide que la température minimale est remise en chauffe (minimum + 1 °C).
        Jamais en heures pleines rouges (Grégory, 08/12/2026 : priorité à l'extinction des chauffages) : la pièce froide
        est seulement signalée (rappel → alerte Hector), une fois par pièce et par jour, et une zone remise en chauffe
        auparavant par ce garde-fou repart vers l'arrêt."""
        mini = _nombre(_valeur((self.fiche.get("garde_fous") or {}).get("temperature_minimale"), reg))
        if mini is None:
            return []
        rouge_hp = obs.get("tempo") == "Rouge" and not obs.get("heures_creuses")
        e, etapes, pieces, froides = obs["etats"], [], [], []
        for ent in mem.get("photo") or {}:
            piece = (self.inventaire.get(ent) or {}).get("piece")
            t = (obs.get("temperatures") or {}).get(piece)
            if ent.startswith("climate.") and t is not None and t < mini:
                froides.append((piece, t))
                if (e.get(ent) or {}).get("state") == "off" and not rouge_hp:
                    etapes += [{"service": "climate.set_hvac_mode", "entite": ent, "donnees": {"hvac_mode": "heat"}},
                               {"service": "climate.set_temperature", "entite": ent, "donnees": {"temperature": mini + 1}}]
                    pieces.append(f"{piece} {nombre_fr(t)} °C")
        if rouge_hp:
            for c in (mem.get("cibles") or {}).values():
                if c.get("garde_fou") or (c.get("hvac") == "heat" and c.get("temp") == mini + 1):   # 2e cas : cibles d'avant 0.14.2
                    c.update(hvac="off", temp=None, garde_fou=False)
            jour, signale, d = (maintenant.date().isoformat() if maintenant else ""), mem.setdefault("froid_signale", {}), []
            for piece, t in froides:
                if signale.get(piece) != jour:
                    signale[piece] = jour
                    d.append({"type": "rappeler", "routine": self.id,
                              "texte": f"{piece} à {nombre_fr(t)} °C, sous le minimum de {nombre_fr(mini)} °C : rien rallumé (heures pleines rouges)"})
            return d
        if not etapes:
            return []
        cibles = {x["entite"]: {"hvac": "heat", "temp": mini + 1, "garde_fou": True} for x in etapes}
        return [self._decision("Automatique", "garde_fou", f"{self.nom} : garde-fou, remis en chauffe à {nombre_fr(mini + 1)} °C ({', '.join(pieces)})",
                               etapes, None, auto=True, cibles=cibles)]

    def _recouper(self, obs, mem, reg, maintenant):
        """Délestage en cours (Jour rouge) : un de ses appareils rallumé par une AUTOMATISATION ou une PROGRAMMATION est
        recoupé aussitôt — ex. Puissance maximale qui remet un radiateur qu'elle avait coupé avant 6 h, ou l'appli d'un
        fabricant. Jour rouge l'emporte (Grégory, 30/11/2026). Complète `maintenir` (zones de la PAC suivies par leur
        consigne, avec la durée de dérogation pour un geste) : ici seulement les appareils sans consigne suivie
        (interrupteurs, et zones déjà arrêtées à 6 h). Jamais contre un geste de Grégory (état changé par un utilisateur),
        ni pendant le délai de grâce qui suit une action. L'appareil recoupé entre dans la photo : remis à la fin."""
        if self.niveau != "delestage":
            return []
        e, suivies, agi = obs["etats"], set(mem.get("cibles") or {}), mem.get("agi_le") or {}
        etapes, photo, _ = self._etapes(obs, reg)
        garder = []
        for x in etapes:
            ent = x["entite"]
            if ent in suivies or ((e.get(ent) or {}).get("context") or {}).get("user_id"):
                continue
            if agi.get(ent) and maintenant - datetime.fromisoformat(agi[ent]) < GRACE:
                continue
            garder.append(x)
        if not garder:
            return []
        ents = sorted({x["entite"] for x in garder})
        noms = ", ".join((self.inventaire.get(x) or {}).get("nom") or x for x in ents)
        return [self._decision("Automatique", "recoupe", f"{self.nom} : recoupé, rallumé pendant le délestage ({noms})", garder, None,
                               auto=True, prendre=ents, photo={k: v for k, v in photo.items() if k in ents})]

    @staticmethod
    def restaurer(photo):
        return [x for ent, p in (photo or {}).items() for x in restaurer_appareil(ent, p)]

    # ---------- décision ----------
    def decider(self, obs, mem, reg, maintenant):
        mode, gf = reg.get("mode", "Me proposer"), self.fiche.get("garde_fous") or {}
        reg = {**self.valeurs(), **reg}
        horaire = self._horaire()
        debut_plage = plage(horaire, reg, maintenant)[1] if horaire else None
        occ = (debut_plage or maintenant).date().isoformat()
        bloque = self.niveau != "delestage" and (obs.get("jour_rouge_actif") or obs.get("delestage_en_cours"))
        dans = self.situation(obs, mem, reg, maintenant)
        d = []

        if mem.get("actif"):
            duree_max = _nombre(_valeur(gf.get("duree_maximale_h"), reg))
            depasse = duree_max and maintenant - _date(mem, "debut") > timedelta(hours=duree_max)
            if dans and mode != "Désactivé" and not depasse:
                gf_d = self._garde_fou(obs, mem, reg, maintenant)
                if any(x["type"] != "rappeler" for x in gf_d):
                    return d + gf_d
                return d + gf_d + maintenir(self, obs["etats"], mem, maintenant, obs.get("duree_derogation_h", 2)) + self._recouper(obs, mem, reg, maintenant)
            if self.fiche.get("a_la_fin", "remettre_comme_avant") == "rien":
                return [{"type": "liberer", "routine": self.id, "cle": "fin", "liberer": list(mem.get("photo") or {})}]
            if bloque:
                if not mem.get("attente"):
                    mem["attente"] = True
                    d.append({"type": "noter", "routine": self.id, "texte": f"{self.nom} : remise en état après la fin du délestage"})
                return d
            raison = "routine désactivée" if mode == "Désactivé" else "durée maximale atteinte" if depasse else "situation terminée"
            return [self._decision(mode, "fin", f"{self.nom} : appareils remis comme avant ({raison})",
                                   self.restaurer(mem.get("photo")), None, auto=True, liberer=list(mem.get("photo") or {}))]

        if mode == "Désactivé":
            return self._retirer("debut", f"plan_{occ}")
        if dans:
            if occ in (mem.get("finies") or []) or bloque or self.en_retrait(mem, maintenant):
                return self._retirer("debut")
            etapes, photo, rappels = self._etapes(obs, reg)
            for m in rappels:
                if mem.get("rappel_le") != occ:
                    d.append({"type": "rappeler", "routine": self.id, "texte": m})
                    mem["rappel_le"] = occ
            if etapes:
                accord = mode == "Automatique" or (mem.get("accords") or {}).get(occ)
                d.append(self._decision("Automatique" if accord else mode, "debut", f"{self.nom} : {self.description()}",
                                        etapes, self.restaurer(photo), prendre=list(photo), photo=photo, occ=occ, cibles=self._cibles))
            return d
        d += self._retirer("debut")
        # Proposition à l'avance (routine de nuit) : tout est réuni sauf l'horaire
        if (mode == "Me proposer" and horaire and debut_plage and debut_plage - maintenant <= ANTICIPATION
                and not (mem.get("accords") or {}).get(occ) and occ not in (mem.get("refus") or [])
                and self.situation(obs, mem, reg, maintenant, sans_horaire=True)):
            d.append(self._decision(mode, f"plan_{occ}", f"{self.nom} : {self.description()}, de {heure_fr(_valeur(horaire['de'], reg))} à "
                                    f"{heure_fr(_valeur(horaire['a'], reg))} — d'accord ?", [], None, occ=occ, expire=debut_plage.isoformat()))
        else:
            d += self._retirer(f"plan_{occ}")
        return d

    def description(self):
        reg, morceaux = self.valeurs(), []
        noms = {"allumer": "allumer", "eteindre": "éteindre", "arreter_chauffage": "arrêter", "mode_chauffage": "mode",
                "consigne": "consigne", "volet": "volets", "rappeler": "rappel"}
        for a in self.fiche.get("faire") or []:
            n = len(resoudre(a.get("appareils"), self.inventaire))
            if a["brique"] == "consigne":
                v = f"{nombre_fr(_valeur(a['ecart'], reg), True)} °C" if "ecart" in a else f"{nombre_fr(_valeur(a.get('valeur'), reg))} °C"
                morceaux.append(f"consigne {v} ({n} appareil{'s' if n > 1 else ''})")
            else:
                morceaux.append(f"{noms[a['brique']]} ({n})" if a["brique"] != "rappeler" else "rappel")
        return ", ".join(morceaux)

    def executee(self, decision, mem, maintenant):
        cle = decision.get("cle") or ""
        self.noter_action(decision, mem, maintenant)
        if cle == "debut":
            mem.update(actif=True, photo=decision.get("photo") or {}, debut=maintenant.isoformat(), occ=decision.get("occ"), attente=False,
                       cibles=decision.get("cibles") or {}, gestes={})
        elif cle == "garde_fou":
            mem.setdefault("cibles", {}).update(decision.get("cibles") or {})
        elif cle == "recoupe":
            for k, v in (decision.get("photo") or {}).items():
                mem.setdefault("photo", {}).setdefault(k, v)   # l'état d'avant le délestage, s'il était déjà connu, est gardé
        elif cle == "fin":
            finies = (mem.get("finies") or [])[-10:]
            if self._horaire() and mem.get("occ"):
                finies.append(mem["occ"])
            mem.update(actif=False, photo={}, attente=False, finies=finies, cibles={}, gestes={})
        elif cle.startswith("plan_"):
            mem.setdefault("accords", {})[decision.get("occ")] = True

    def annulee(self, decision, mem, maintenant):
        super().annulee(decision, mem, maintenant)
        if decision.get("cle") == "debut":
            mem.update(actif=False, photo={}, finies=(mem.get("finies") or [])[-10:] + [mem.get("occ")])

    def refusee(self, cle, mem, maintenant):
        if cle.startswith("plan_"):
            mem["refus"] = (mem.get("refus") or [])[-10:] + [cle[5:]]
        else:
            super().refusee(cle, mem, maintenant)

    def resume(self, mem):
        return {"fiche": True, "icone": self.icone, "en_cours": bool(mem.get("actif")), "description": self.description(),
                "reglages": self.fiche.get("reglages") or {}, "a_la_fin": self.fiche.get("a_la_fin", "remettre_comme_avant"),
                "accords": sorted((mem.get("accords") or {}).keys())[-3:],
                "contenu": self.fiche}  # fiche complète : l'atelier de GM Home la reprend pour la modifier


PRECHAUFFAGE = {
    "id": "prechauffage_rouge", "nom": "Préchauffage avant un jour rouge", "icone": "🌡️", "niveau": "optimisation",
    "mode": "Me proposer",
    "reglages": {
        "ecart": {"nom": "Hausse de consigne", "valeur": 1.5, "unite": "°C", "min": 0.5, "max": 3, "pas": 0.5},
        "debut": {"nom": "Début", "valeur": "02:00", "type": "heure"},
        "fin": {"nom": "Fin", "valeur": "05:50", "type": "heure"},
    },
    "quand": [{"brique": "tempo", "jour": "demain", "couleur": "Rouge", "periode": "toute"},
              {"brique": "horaire", "de": "{debut}", "a": "{fin}"}],
    "seulement_si": [{"brique": "location", "active": False}, {"brique": "presence", "etat": "occupee"}],
    "faire": [{"brique": "consigne", "appareils": {"type": "pac"}, "ecart": "{ecart}"}],
    "a_la_fin": "remettre_comme_avant",
    "garde_fous": {"consigne_maximale": 23},
    "creee_le": "2026-11-30T15:00:00+01:00", "creee_par": "gregory", "source": "docs/FICHES_ROUTINES.md",
}
JOUR_ROUGE = {
    "id": "jour_rouge", "nom": "Jour rouge", "icone": "🔴", "niveau": "delestage",
    "mode": "Désactivé",  # activée à la bascule (l'automatisation Home Assistant « delestage_jour_rouge » est alors coupée)
    "reglages": {"temperature_minimale": {"nom": "Température minimale", "valeur": 15, "unite": "°C", "min": 10, "max": 19, "pas": 0.5}},
    "quand": [{"brique": "tempo", "jour": "aujourdhui", "couleur": "Rouge", "periode": "heures_pleines"}],
    # Pas de condition « location » : la maison n'est pas louée les jours rouges ; le Jour rouge l'emporte (Grégory, 30/11/2026)
    "seulement_si": [],
    "faire": [{"brique": "arreter_chauffage", "appareils": {"type": "chauffage"}},
              {"brique": "eteindre", "appareils": {"seulement": ["switch.chauffage_sonoff_1000a9271b"]}}],
    "a_la_fin": "remettre_comme_avant",
    "garde_fous": {"temperature_minimale": "{temperature_minimale}"},
    "indicateur": "input_boolean.delestage_jour_rouge_actif",
    "creee_le": "2026-11-30T17:00:00+01:00", "creee_par": "gregory", "source": "automatisation delestage_jour_rouge (29/11/2026)",
}
FICHES_PAR_DEFAUT = [PRECHAUFFAGE, JOUR_ROUGE]
