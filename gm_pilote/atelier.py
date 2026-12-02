"""Atelier des routines (GM Pilote 0.6.0) : demandes venues de GM Home (et d'Hector par GM Home) pour une fiche.

Canal : GM Home appelle le script Home Assistant `script.gm_pilote_fiche` (action, demande, fiche) ; le script émet
l'événement `gm_pilote_fiche`, que GM Pilote écoute. Actions :
  - verifier    : vérification de la fiche, appareils réellement concernés, chocs avec les autres routines, essai à blanc
                  sur les 7 derniers jours d'historique — rien n'est enregistré ;
  - enregistrer : la même vérification, puis la fiche est enregistrée (une nouvelle fiche démarre en « Me proposer ») ;
  - supprimer   : suppression d'une fiche (refusée si elle est en cours : la désactiver d'abord).
Le résultat de chaque demande est publié dans `sensor.gm_pilote` (attribut `demandes`, les 5 dernières).
L'essai à blanc ne commande rien et n'invente aucun chiffre : il compte quand la situation aurait été réunie.
"""
import json
from datetime import datetime, timedelta

from fiches import FicheRoutine, plage, verifier_fiche
from routines import analyser_chocs

PAS = timedelta(minutes=5)
HISTORIQUE = timedelta(days=7)
ACTIONS = ("verifier", "enregistrer", "supprimer")


def lire_fiche(brute):
    """La fiche arrive en texte JSON (ou déjà décodée par le moteur de modèles de Home Assistant)."""
    if isinstance(brute, dict):
        return brute
    try:
        f = json.loads(brute)
    except (TypeError, ValueError):
        return None
    return f if isinstance(f, dict) else None


def entites_utiles(fiche, opt, etats):
    """Entités dont l'historique sert à rejouer la situation de la fiche."""
    ents = {opt["couleur_tempo"], opt["couleur_tempo_demain"], opt["tempo_changement"], opt["heures_creuses"],
            "input_boolean.mode_location", "input_boolean.delestage_jour_rouge_actif", "input_text.delestage_en_cours"}
    briques = []

    def tout(liste):
        for b in liste or []:
            briques.append(b)
            if b.get("brique") == "une_de":
                tout(b.get("briques"))
    tout(fiche.get("quand"))
    tout(fiche.get("seulement_si"))
    for b in briques:
        t = b.get("brique")
        if t == "surplus":
            ents.add(opt["puissance_reseau"])
        elif t == "etat" and b.get("appareil"):
            ents.add(b["appareil"])
        elif t == "mesure" and b.get("capteur"):
            ents.add(b["capteur"])
        elif t == "temperature":
            ents |= {opt["sonde_exterieure"], opt["sonde_piscine"]}
        elif t == "prevision_solaire":
            ents |= {"sensor.prevision_solaire_maison_aujourdhui", "sensor.prevision_solaire_maison_demain"}
        elif t == "presence":
            tels = str((etats.get("input_text.telephones_presence") or {}).get("state") or "")
            ents |= {x for x in tels.split(",") if x.startswith("device_tracker.")}
    return sorted(e for e in ents if e)


def _etat_a(historique, entite, t):
    """Dernier état connu de `entite` à l'instant t (historique trié par date)."""
    etat = None
    for quand, valeur in historique.get(entite, []):
        if quand > t:
            break
        etat = valeur
    return etat


def essai_a_blanc(fiche, opt, inventaire, historique, debut, fin, temperatures_pieces=None):
    """Rejoue la situation de la fiche toutes les 5 min entre debut et fin. Renvoie les périodes où elle aurait agi."""
    r = FicheRoutine(fiche, opt, inventaire)
    reg = r.valeurs()
    tels = [e for e in historique if e.startswith("device_tracker.")]
    mem, periodes, en_cours, vide_depuis = {}, [], None, None
    t = debut.replace(minute=debut.minute - debut.minute % 5, second=0, microsecond=0)  # pas calé sur les 5 minutes
    while t <= fin:
        e = {ent: {"state": _etat_a(historique, ent, t)} for ent in historique}
        chg = e.get(opt["tempo_changement"], {}).get("state")
        try:
            change = bool(chg) and datetime.fromisoformat(chg) <= t
        except ValueError:
            change = False
        tempo = e.get(opt["couleur_tempo_demain" if change else "couleur_tempo"], {}).get("state")
        etats_tels = [e[x]["state"] for x in tels]
        vide = None if not tels or any(s not in ("home", "not_home") for s in etats_tels) else all(s == "not_home" for s in etats_tels)
        vide_depuis = (vide_depuis or t) if vide else None
        modes = set()
        if vide is not None:
            modes.add("vide" if vide else "occupee")
        if e.get("input_boolean.mode_location", {}).get("state") == "on":
            modes.add("location")
        if e.get("input_boolean.delestage_jour_rouge_actif", {}).get("state") == "on":
            modes.add("jour_rouge")
        temperatures = dict(temperatures_pieces or {})
        for nom, ent in (("exterieur", opt["sonde_exterieure"]), ("piscine", opt["sonde_piscine"])):
            try:
                temperatures[nom] = float(e.get(ent, {}).get("state"))
            except (TypeError, ValueError):
                pass
        obs = {"etats": e, "tempo": tempo, "tempo_demain": e.get(opt["couleur_tempo_demain"], {}).get("state"),
               "heures_creuses": e.get(opt["heures_creuses"], {}).get("state") == "on", "modes": modes,
               "en_cours": {"jour_rouge"} if "jour_rouge" in modes else set(), "temperatures": temperatures,
               "presence": {"vide": vide, "depuis": vide_depuis}}
        dans = r.situation(obs, mem, reg, t)
        if dans and not en_cours:
            en_cours = t
        elif not dans and en_cours:
            periodes.append((en_cours, t))
            en_cours = None
        t += PAS
    if en_cours:
        periodes.append((en_cours, fin))
    heures = sum((b - a).total_seconds() for a, b in periodes) / 3600
    return {"du": debut.isoformat(timespec="minutes"), "au": fin.isoformat(timespec="minutes"), "fois": len(periodes),
            "heures": round(heures, 1),
            "exemples": [{"debut": a.isoformat(timespec="minutes"), "fin": b.isoformat(timespec="minutes")} for a, b in periodes[-5:]],
            "note": "Situation rejouée toutes les 5 min sur l'historique ; aucune commande, aucune estimation de gain."}


def analyser(pilote, fiche, maintenant, historique=None):
    """Vérification complète d'une fiche (sans l'enregistrer)."""
    from pilote import INTERDITS  # import tardif : pilote importe ce module
    raisons = verifier_fiche(fiche, INTERDITS)
    codees = {r.id for r in pilote.routines if not isinstance(r, FicheRoutine)}
    if fiche.get("id") in codees:
        raisons.append("identifiant déjà pris par une routine intégrée")
    if raisons:
        return {"ok": False, "raisons": raisons}
    routine = FicheRoutine(fiche, pilote.opt, pilote.inventaire)
    autres = [r for r in pilote.routines if r.id != fiche["id"]]
    remplacees = {r.id for r in autres + [routine] if isinstance(r, FicheRoutine) and r.fiche.get("mode") != "Désactivé"}
    chocs = [c for c in analyser_chocs(autres + [routine], pilote.etats, pilote.programmations, remplacees=remplacees)
             if fiche["id"] in c["routines"]]
    appareils = [{"entite": e, "nom": (pilote.inventaire.get(e) or {}).get("nom") or e} for e in routine.appareils()]
    res = {"ok": True, "raisons": [], "appareils": appareils, "chocs": chocs, "description": routine.description()}
    if not appareils and any(a.get("brique") != "rappeler" for a in fiche.get("faire") or []):
        res["avertissements"] = ["aucun appareil ne correspond aux sélecteurs"]
    if historique is not None:
        res["essai"] = essai_a_blanc(fiche, pilote.opt, pilote.inventaire, historique, maintenant - HISTORIQUE, maintenant,
                                     pilote.temperatures())
    return res


async def traiter(pilote, maintenant, donnees):
    """Une demande de l'atelier. Renvoie le résultat publié."""
    action, demande = donnees.get("action"), str(donnees.get("demande") or "")[:40]
    res = {"demande": demande, "action": action, "le": maintenant.isoformat(timespec="seconds")}
    if action not in ACTIONS:
        return {**res, "ok": False, "raisons": ["action inconnue"]}
    if action == "supprimer":
        ident = str(donnees.get("fiche") or "")
        routine = pilote._routine(ident)
        if not isinstance(routine, FicheRoutine):
            return {**res, "ok": False, "raisons": ["fiche inconnue"]}
        if pilote._mem(routine).get("actif"):
            return {**res, "ok": False, "raisons": ["routine en cours : la désactiver d'abord"]}
        (pilote.dossier_fiches / f"{ident}.json").unlink(missing_ok=True)
        pilote.routines = [r for r in pilote.routines if r.id != ident]
        pilote.mem["propositions"] = [p for p in pilote.mem["propositions"] if p["routine"] != ident]
        await pilote.noter(maintenant, ident, f"Fiche supprimée : {routine.nom}", origine="utilisateur")
        return {**res, "ok": True, "fiche": ident}
    fiche = lire_fiche(donnees.get("fiche"))
    if fiche is None:
        return {**res, "ok": False, "raisons": ["fiche illisible"]}
    existante = pilote._routine(fiche.get("id"))
    nouvelle = not isinstance(existante, FicheRoutine)
    if nouvelle and fiche.get("mode") == "Automatique":
        fiche["mode"] = "Me proposer"  # toute nouvelle routine démarre en « Me proposer » (décision de Grégory)
    if not nouvelle:
        fiche.setdefault("creee_le", existante.fiche.get("creee_le"))
        fiche.setdefault("creee_par", existante.fiche.get("creee_par"))
    fiche.setdefault("creee_le", maintenant.isoformat(timespec="seconds"))
    fiche.setdefault("creee_par", "gregory")
    historique = None
    if action == "verifier":
        try:
            ents = entites_utiles(fiche, pilote.opt, pilote.etats)
            historique = await pilote.ha.historique(ents, maintenant - HISTORIQUE, maintenant)
        except Exception as err:  # noqa: BLE001 — l'essai à blanc est un plus
            res["avertissements"] = [f"essai à blanc impossible : {err}"]
    a = analyser(pilote, fiche, maintenant, historique)
    res.update({k: v for k, v in a.items() if k != "avertissements"})
    res["avertissements"] = res.get("avertissements", []) + a.get("avertissements", [])
    res["fiche"] = fiche["id"] if isinstance(fiche.get("id"), str) else None
    if action == "enregistrer" and a["ok"]:
        if not nouvelle:
            fiche["modifiee_le"] = maintenant.isoformat(timespec="seconds")
        pilote.enregistrer_fiche(fiche)
        routine = FicheRoutine(fiche, pilote.opt, pilote.inventaire)
        pilote.routines = [r for r in pilote.routines if r.id != fiche["id"]] + [routine]
        await pilote.noter(maintenant, fiche["id"], f"Fiche {'créée' if nouvelle else 'modifiée'} : {fiche['nom']} ({fiche['mode']})",
                           origine="utilisateur")
        res["enregistree"] = True
    return res
