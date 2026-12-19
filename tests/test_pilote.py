"""Tests de GM Pilote (python3 -m pytest tests/) : routines (chauffe-eau, présence), arbitrage, chocs, boucle complète."""
import json, os, sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gm_pilote"))
from routines import ChauffeEau, Presence, analyser_chocs  # noqa: E402
from pilote import DEFAUTS, Pilote  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
MIDI = datetime(2026, 7, 1, 12, 0, tzinfo=PARIS)
OPT = {**DEFAUTS, "chauffe_eau_interrupteur": "switch.ce", "chauffe_eau_puissance": "sensor.ce_p", "puissance_reseau": "sensor.reseau",
       "heures_creuses": "binary_sensor.hc", "couleur_tempo": "sensor.tempo", "zones_pac": ["climate.z0", "climate.z1"],
       "pac_absence": "switch.pac_absence"}


def types(d):
    return [(x["type"], x.get("cle")) for x in d if x["type"] not in ("noter", "liberer")]


def actions(d):
    return [t for t in types(d) if t[0] in ("agir", "proposer")]


# ---------------------------------------------------------------- chauffe-eau
def obs_ce(reseau=0.0, on=False, p=0.0, hc=False, tempo="Bleu", delestage=False, rouge=False):
    e = {"switch.ce": {"state": "on" if on else "off"}, "sensor.ce_p": {"state": str(p)}, "sensor.reseau": {"state": str(reseau)}}
    return {"etats": e, "heures_creuses": hc, "tempo": tempo, "delestage_en_cours": delestage, "jour_rouge_actif": rouge}


def derouler(r, mem, reg, etapes):
    d = []
    for minute, o in etapes:
        d = r.decider(o, mem, reg, MIDI + timedelta(minutes=minute))
    return d


AUTO = {"mode": "Automatique", "marge": 25, "demarrages_max": 4}
PROPOSER = {**AUTO, "mode": "Me proposer"}
CE = lambda: ChauffeEau(OPT)  # noqa: E731


def test_surplus_confirme_3_min_allume_en_automatique():
    r, mem = CE(), {}
    assert ("agir", "ce_solaire") not in types(derouler(r, mem, AUTO, [(0, obs_ce(-2000)), (2, obs_ce(-2000))]))
    d = derouler(r, mem, AUTO, [(3, obs_ce(-2000))])
    assert ("agir", "ce_solaire") in types(d)
    x = next(x for x in d if x.get("cle") == "ce_solaire")
    assert x["etapes"] == [{"service": "switch.turn_on", "entite": "switch.ce"}] and x["prendre"] == ["switch.ce"]


def test_surplus_insuffisant_ou_interrompu():
    r = CE()
    assert ("agir", "ce_solaire") not in types(derouler(r, {}, AUTO, [(m, obs_ce(-700)) for m in range(6)]))
    assert ("agir", "ce_solaire") not in types(derouler(r, {}, AUTO, [(0, obs_ce(-2000)), (2, obs_ce(100)), (4, obs_ce(-2000))]))


def test_seuil_economique_selon_la_couleur():
    """Décision de Grégory (04/12/2026) : seuil économique, pas de revente, marge 25 %."""
    r = CE()
    attendu = {"Bleu": (815, 1847), "Blanc": (881, 1759), "Rouge": (1826, 499)}
    for couleur, (marche, import_max) in attendu.items():
        s = r.seuils(obs_ce(tempo=couleur), {}, AUTO)
        assert (s["marche"], s["import_max"], s["genereux"]) == (marche, import_max, False), couleur
    o = obs_ce(tempo="Blanc")
    o["etats"]["sensor.prix_electricite_tempo"] = {"state": "0.25"}       # HP lu en direct
    assert r.seuils(o, {}, AUTO)["hp"] == 0.25
    assert r.seuils(obs_ce(), {"puissance_ballon": 1800}, {**AUTO, "marge": 0})["marche"] == round(1800 * (1 - 0.1356 / 0.1615))
    mem = {}
    d = derouler(r, mem, AUTO, [(0, obs_ce(-900, tempo="Blanc")), (3, obs_ce(-900, tempo="Blanc"))])
    assert "rentable dès 881 W" in next(x for x in d if x.get("cle") == "ce_solaire")["texte"]


def test_journee_genereuse_attend_le_gros_surplus_et_besoin_mesure_la_nuit():
    r, mem = CE(), {}
    o = obs_ce(-1200)
    o["etats"]["sensor.prevision_solaire_maison_restant_aujourdhui"] = {"state": "12"}
    s = r.seuils(o, mem, AUTO)
    assert s["genereux"] and s["marche"] == 1900 and s["import_max"] == 500
    assert ("agir", "ce_solaire") not in types(derouler(r, mem, AUTO, [(m, o) for m in range(6)]))
    o["etats"]["sensor.prevision_solaire_maison_restant_aujourdhui"] = {"state": "6"}   # 6 < 2 × 5 kWh : seuil rentable
    assert ("agir", "ce_solaire") in types(derouler(r, {}, AUTO, [(0, o), (3, o)]))
    # nuit : 2 h à 2 kW mesurées → besoin 4 kWh ; 6 kWh restants ne suffisent pas (< 8)
    soir, mem = datetime(2026, 7, 1, 22, 0, tzinfo=PARIS), {"hc_nuit": "2026-07-01"}
    for minute in range(0, 121):
        r.decider(obs_ce(2000, True, 2000, hc=True), mem, AUTO, soir + timedelta(minutes=minute))
    r.decider(obs_ce(0), mem, AUTO, soir + timedelta(hours=8))
    assert mem["besoin_kwh"] == 4.0 and r.resume(mem)["besoin_nuit_kwh"] == 4.0
    o["etats"]["sensor.prevision_solaire_maison_restant_aujourdhui"] = {"state": "8"}
    assert r.seuils(o, mem, AUTO)["genereux"]


def test_jour_rouge_jamais_de_chauffe_au_soleil():
    r = CE()
    assert not actions(derouler(r, {}, AUTO, [(m, obs_ce(-3000, tempo="Rouge")) for m in range(6)]))
    mem = {"solaire": True, "solaire_depuis": MIDI.isoformat()}
    d = r.decider(obs_ce(-1000, True, 2200, tempo="Rouge"), mem, PROPOSER, MIDI + timedelta(minutes=1))
    assert ("agir", "ce_arret") in types(d) and "jour rouge" in next(x for x in d if x.get("cle") == "ce_arret")["texte"]
    soir = datetime(2026, 7, 1, 22, 0, 30, tzinfo=PARIS)    # la chauffe de nuit d'un jour rouge reste
    assert ("agir", "ce_hc") in types(r.decider(obs_ce(300, hc=True, tempo="Rouge"), {}, AUTO, soir))


def test_tarifs_tempo():
    from routines import tarifs_tempo
    t = tarifs_tempo("blanc 0,16 0,20")
    assert t["Blanc"] == (0.16, 0.20) and t["Bleu"] == (0.1356, 0.1615) and tarifs_tempo(None)["Rouge"] == (0.1654, 0.7295)


def test_me_proposer_puis_retrait():
    r, mem = CE(), {}
    assert ("proposer", "ce_solaire") in types(derouler(r, mem, PROPOSER, [(0, obs_ce(-2500)), (3, obs_ce(-2500))]))
    assert ("retirer", "ce_solaire") in types(derouler(r, mem, PROPOSER, [(4, obs_ce(300))]))


def test_desactive_et_garde_fous():
    r = CE()
    assert not [x for x in derouler(r, {}, {**AUTO, "mode": "Désactivé"}, [(m, obs_ce(-3000)) for m in range(5)]) if x["type"] in ("agir", "proposer")]
    for k in ({"delestage": True}, {"rouge": True}):
        assert ("agir", "ce_solaire") not in types(derouler(r, {}, AUTO, [(m, obs_ce(-3000, **k)) for m in range(5)]))
    mem = {"jour": MIDI.date().isoformat(), "demarrages": 4}
    assert ("agir", "ce_solaire") not in types(derouler(r, mem, AUTO, [(m, obs_ce(-3000)) for m in range(5)]))


def test_arret_import_apres_marche_minimale_et_arret_minimal():
    r, mem = CE(), {}
    d = derouler(r, mem, AUTO, [(0, obs_ce(-2500)), (3, obs_ce(-2500))])
    r.executee(next(x for x in d if x.get("cle") == "ce_solaire"), mem, MIDI + timedelta(minutes=3))
    assert ("agir", "ce_arret") not in types(derouler(r, mem, AUTO, [(4, obs_ce(1900, True, 2200)), (8, obs_ce(1900, True, 2200))]))
    d = derouler(r, mem, AUTO, [(13, obs_ce(1900, True, 2200))])
    assert ("agir", "ce_arret") in types(d)
    r.executee(next(x for x in d if x.get("cle") == "ce_arret"), mem, MIDI + timedelta(minutes=13))
    assert ("agir", "ce_solaire") not in types(derouler(r, mem, AUTO, [(14, obs_ce(-3000)), (18, obs_ce(-3000))]))


def test_arret_automatique_en_me_proposer_ballon_chaud_et_jour_rouge():
    r = CE()
    mem = {"solaire": True, "solaire_depuis": MIDI.isoformat()}
    d = derouler(r, mem, PROPOSER, [(1, obs_ce(-2000, True, 0)), (4, obs_ce(-2000, True, 0))])
    assert ("agir", "ce_arret") in types(d) and "eau chaude" in next(x for x in d if x.get("cle") == "ce_arret")["texte"]
    mem = {"solaire": True, "solaire_depuis": MIDI.isoformat()}
    assert ("agir", "ce_arret") in types(derouler(r, mem, AUTO, [(1, obs_ce(600, True, 2200, tempo="Rouge")), (4, obs_ce(600, True, 2200, tempo="Rouge"))]))


def test_relais_heures_creuses_et_chauffe_de_nuit():
    """Option b de Grégory (30/11/2026) : la routine remplace le programme Tuya 22 h → 6 h."""
    r, mem = CE(), {"solaire": True, "solaire_depuis": MIDI.isoformat()}
    d = derouler(r, mem, AUTO, [(1, obs_ce(2500, True, 2200, hc=True))])
    assert not [x for x in d if x["type"] == "agir"] and not mem["solaire"]
    soir = datetime(2026, 7, 1, 22, 0, 30, tzinfo=PARIS)
    for reg in (AUTO, PROPOSER):   # toujours automatique (jamais sans eau chaude), même en « Me proposer »
        mem = {}
        d = r.decider(obs_ce(300, hc=True), mem, reg, soir)
        x = next(x for x in d if x.get("cle") == "ce_hc")
        assert x["type"] == "agir" and x["etapes"] == [{"service": "switch.turn_on", "entite": "switch.ce"}] and x["nuit"] == "2026-07-01"
    r.executee(x, mem, soir)
    # une seule fois par nuit (ex. Grégory l'éteint à 1 h : pas relancé)
    assert not actions(r.decider(obs_ce(300, hc=True), mem, AUTO, soir + timedelta(hours=3)))
    # 6 h : fin des heures creuses → arrêté, puisque c'est la routine qui l'a allumé
    d = r.decider(obs_ce(300, True, 2200), mem, AUTO, soir + timedelta(hours=8))
    assert ("agir", "ce_arret") in types(d) and "Fin des heures creuses" in next(x for x in d if x.get("cle") == "ce_arret")["texte"]
    assert not actions(r.decider(obs_ce(300, True, 2200), mem, AUTO, soir + timedelta(hours=8, minutes=1)))   # pas deux fois


def test_chauffe_de_nuit_attend_le_delestage_et_respecte_le_programme_encore_la():
    r, soir = CE(), datetime(2026, 7, 1, 22, 0, 30, tzinfo=PARIS)
    mem = {}
    assert not actions(r.decider(obs_ce(300, hc=True, delestage=True), mem, AUTO, soir))          # Puissance maximale : attendre
    assert ("agir", "ce_hc") in types(r.decider(obs_ce(300, hc=True), mem, AUTO, soir + timedelta(minutes=20)))
    mem = {}
    assert not actions(r.decider(obs_ce(300, True, 2200, hc=True), mem, AUTO, soir))             # déjà allumé par le programme
    assert mem["hc_nuit"] == "2026-07-01" and not mem.get("hc_marche")
    assert not actions(r.decider(obs_ce(300, True, 2200), mem, AUTO, soir + timedelta(hours=8)))  # 6 h : le programme l'arrête lui-même
    assert not [x for x in r.decider(obs_ce(300, hc=True), {}, {**AUTO, "mode": "Désactivé"}, soir) if x["type"] == "agir"]


# ---------------------------------------------------------------- présence
def obs_pr(tel="not_home", z0="heat", z1="off", t0=20.0, rouge=False, location=False, absence_pac="off", coches="device_tracker.fold"):
    e = {"input_text.telephones_presence": {"state": coches}, "device_tracker.fold": {"state": tel},
         "climate.z0": {"state": z0, "attributes": {"preset_mode": "prog", "temperature": t0}},
         "climate.z1": {"state": z1, "attributes": {"preset_mode": "prog", "temperature": None}},
         "switch.pac_absence": {"state": absence_pac}, "input_boolean.mode_location": {"state": "on" if location else "off"}}
    return {"etats": e, "heures_creuses": False, "tempo": "Bleu", "delestage_en_cours": False, "jour_rouge_actif": rouge}


REG_PR = {"mode": "Automatique", "delai_min": 30, "courte": 16, "longue_h": 12}


def test_presence_absence_courte_apres_delai_puis_retour_comme_avant():
    r, mem = Presence(OPT), {}
    assert ("agir", "pr_baisse") not in types(derouler(r, mem, REG_PR, [(0, obs_pr()), (29, obs_pr())]))
    d = derouler(r, mem, REG_PR, [(30, obs_pr())])
    x = next(x for x in d if x.get("cle") == "pr_baisse")
    assert x["type"] == "agir" and x["etapes"] == [{"service": "climate.set_temperature", "entite": "climate.z0", "donnees": {"temperature": 16.0}}]
    assert "climate.z1" not in x["photo"]   # zone arrêtée : pas touchée
    r.executee(x, mem, MIDI)
    assert ("agir", "pr_baisse") not in types(derouler(r, mem, REG_PR, [(40, obs_pr())]))
    d = derouler(r, mem, REG_PR, [(60, obs_pr(tel="home"))])
    y = next(x for x in d if x.get("cle") == "pr_retour")
    assert y["type"] == "agir" and {"service": "climate.set_preset_mode", "entite": "climate.z0", "donnees": {"preset_mode": "prog"}} in y["etapes"]
    r.executee(y, mem, MIDI)
    assert not mem["baisse"]


def test_presence_me_proposer_et_retour_toujours_automatique():
    r, mem = Presence(OPT), {}
    d = derouler(r, mem, {**REG_PR, "mode": "Me proposer"}, [(0, obs_pr()), (31, obs_pr())])
    assert ("proposer", "pr_baisse") in types(d)
    r.executee(next(x for x in d if x.get("cle") == "pr_baisse"), mem, MIDI)
    d = derouler(r, mem, {**REG_PR, "mode": "Me proposer"}, [(40, obs_pr(tel="home"))])
    assert ("agir", "pr_retour") in types(d)


def test_presence_hors_gel_apres_12_h():
    r, mem = Presence(OPT), {}
    d = derouler(r, mem, REG_PR, [(0, obs_pr()), (30, obs_pr())])
    r.executee(next(x for x in d if x.get("cle") == "pr_baisse"), mem, MIDI)
    assert ("agir", "pr_horsgel") not in types(derouler(r, mem, REG_PR, [(11 * 60, obs_pr())]))
    d = derouler(r, mem, REG_PR, [(12 * 60, obs_pr())])
    h = next(x for x in d if x.get("cle") == "pr_horsgel")
    assert h["etapes"] == [{"service": "switch.turn_on", "entite": "switch.pac_absence"}]
    r.executee(h, mem, MIDI)
    d = derouler(r, mem, REG_PR, [(13 * 60, obs_pr(tel="home", absence_pac="on"))])
    y = next(x for x in d if x.get("cle") == "pr_retour")
    assert y["etapes"][0] == {"service": "switch.turn_off", "entite": "switch.pac_absence"}


def test_presence_jour_rouge_location_et_telephones_inconnus():
    r = Presence(OPT)
    # jour rouge en cours : pas de baisse (la PAC est déjà coupée)
    assert ("agir", "pr_baisse") not in types(derouler(r, {}, REG_PR, [(0, obs_pr(rouge=True)), (40, obs_pr(rouge=True))]))
    # retour un jour rouge : les réglages attendent la fin du délestage
    mem = {"baisse": True, "photo": {"climate.z0": {"hvac_mode": "heat", "preset_mode": "prog", "temperature": 20}}}
    assert ("agir", "pr_retour") not in types(derouler(r, mem, REG_PR, [(0, obs_pr(tel="home", rouge=True))]))
    assert ("agir", "pr_retour") in types(derouler(r, mem, REG_PR, [(1, obs_pr(tel="home"))]))
    # location : rien, et remise en état si la routine avait agi
    assert ("agir", "pr_baisse") not in types(derouler(r, {}, REG_PR, [(0, obs_pr(location=True)), (40, obs_pr(location=True))]))
    mem = {"baisse": True, "photo": {"climate.z0": {"hvac_mode": "heat", "preset_mode": "prog"}}}
    assert ("agir", "pr_retour") in types(derouler(r, mem, REG_PR, [(0, obs_pr(location=True))]))
    # Freebox en panne ou aucun téléphone coché : aucune décision
    assert derouler(r, {}, REG_PR, [(0, obs_pr(tel="unavailable")), (40, obs_pr(tel="unavailable"))]) == []
    assert not [x for x in derouler(r, {}, REG_PR, [(0, obs_pr(coches="")), (40, obs_pr(coches=""))]) if x["type"] in ("agir", "proposer")]


def test_chocs_entre_routines():
    etats = {"input_text.ordre_de_delestage_1": {"state": "switch.chauffe_eau_interrupteur_1,climate.maison_room_0_climatisation"}}
    chocs = analyser_chocs([Presence(DEFAUTS), ChauffeEau(DEFAUTS)], etats)
    paires = {tuple(c["routines"]): c for c in chocs}
    assert paires[("presence", "jour_rouge")]["gagnant"] == "jour_rouge"
    assert paires[("chauffe_eau", "puissance_maximale")]["gagnant"] == "puissance_maximale"
    assert ("presence", "chauffe_eau") not in paires


# ---------------------------------------------------------------- boucle complète avec un faux Home Assistant
class FauxHA:
    def __init__(self, etats):
        self.e = {k: ({"entity_id": k, **v} if isinstance(v, dict) else {"entity_id": k, "state": v}) for k, v in etats.items()}
        self.appels, self.publie = [], {}

    async def etats(self):
        return json.loads(json.dumps(self.e))

    async def appeler(self, service, donnees):
        self.appels.append((service, donnees))
        ent = donnees.get("entity_id")
        if service == "input_text.set_value":
            self.e[ent]["state"] = donnees["value"]
        elif service in ("switch.turn_on", "switch.turn_off"):
            self.e[ent]["state"] = "on" if service.endswith("on") else "off"
        elif service == "climate.set_temperature":
            self.e[ent]["attributes"].update(temperature=donnees["temperature"], preset_mode="override")
        elif service == "climate.set_preset_mode":
            self.e[ent]["attributes"].update(preset_mode=donnees["preset_mode"])
        elif service == "climate.set_hvac_mode":
            self.e[ent]["state"] = donnees["hvac_mode"]

    async def carnet(self, debut, fin):
        return []

    async def publier(self, entite, etat, attributs):
        self.publie[entite] = (etat, json.loads(json.dumps(attributs)))


def faux(mode_ce="Me proposer", mode_pr="Désactivé", tel="home"):
    return FauxHA({"switch.ce": "off", "sensor.ce_p": "0", "sensor.reseau": "-2600", "binary_sensor.hc": "off", "sensor.tempo": "Bleu",
                   "input_select.strategie_chauffe_eau": mode_ce, "input_select.strategie_presence": mode_pr,
                   "input_text.gm_pilote_decision": "", "input_text.delestage_en_cours": "", "input_boolean.delestage_jour_rouge_actif": "off",
                   "input_text.telephones_presence": "device_tracker.fold", "device_tracker.fold": tel, "switch.pac_absence": "off",
                   "input_boolean.mode_location": "off",
                   "climate.z0": {"state": "heat", "attributes": {"preset_mode": "prog", "temperature": 20.0}},
                   "climate.z1": {"state": "off", "attributes": {"preset_mode": "prog", "temperature": None}}})


async def test_boucle_proposer_accepter_puis_annuler(tmp_path):
    ha = faux()
    p = Pilote(ha, OPT, tmp_path)
    for m in (0, 1, 2, 3):
        await p.cycle(MIDI + timedelta(minutes=m))
    props = ha.publie["sensor.gm_pilote"][1]["propositions"]
    assert len(props) == 1 and ha.e["switch.ce"]["state"] == "off"
    ha.e["input_text.gm_pilote_decision"]["state"] = f"accepter:{props[0]['id']}"
    await p.cycle(MIDI + timedelta(minutes=4))
    assert ha.e["switch.ce"]["state"] == "on" and ha.e["input_text.gm_pilote_decision"]["state"] == ""
    attrs = ha.publie["sensor.gm_pilote"][1]
    assert not attrs["propositions"] and attrs["routines"]["chauffe_eau"]["en_cours"]
    assert attrs["pilotes"] == {"switch.ce": "chauffe_eau"}
    action = next(x for x in attrs["journal"] if x["inverse"])
    ha.e["input_text.gm_pilote_decision"]["state"] = f"annuler:{action['id']}"
    await p.cycle(MIDI + timedelta(minutes=5))
    assert ha.e["switch.ce"]["state"] == "off" and ha.publie["sensor.gm_pilote"][1]["journal"][0]["annule"] == action["id"]
    assert ha.publie["sensor.gm_pilote"][1]["pilotes"] == {}
    assert Pilote(ha, OPT, tmp_path).mem["routines"]["chauffe_eau"]["refus_jusqu"]   # mémoire gardée sur disque


async def test_boucle_presence_baisse_et_retour(tmp_path):
    ha = faux(mode_ce="Désactivé", mode_pr="Automatique", tel="not_home")
    p = Pilote(ha, OPT, tmp_path)
    await p.cycle(MIDI)
    await p.cycle(MIDI + timedelta(minutes=31))
    assert ha.e["climate.z0"]["attributes"]["temperature"] == 16.0 and ha.e["climate.z1"]["state"] == "off"
    assert ha.publie["sensor.gm_pilote"][1]["routines"]["presence"]["absence_courte"]
    ha.e["device_tracker.fold"]["state"] = "home"
    await p.cycle(MIDI + timedelta(minutes=50))
    assert ha.e["climate.z0"]["attributes"]["preset_mode"] == "prog" and ha.e["climate.z0"]["state"] == "heat"
    assert ha.publie["sensor.gm_pilote"][1]["pilotes"] == {}


async def test_arbitrage_un_seul_pilote_par_appareil(tmp_path):
    p = Pilote(faux(), OPT, tmp_path)
    p.etats = await p.ha.etats()
    p.mem["pilotes"]["climate.z0"] = "presence"
    ce = p._routine("chauffe_eau")
    ce.appareils = lambda: ["switch.ce", "climate.z0"]   # routine moins prioritaire qui voudrait la même zone
    r = await p.executer(MIDI, {"routine": "chauffe_eau", "texte": "x", "etapes": [{"service": "climate.set_temperature", "entite": "climate.z0", "donnees": {"temperature": 25}}]})
    assert r is None and not [a for a in p.ha.appels if a[0] == "climate.set_temperature"]


async def test_garde_fous_communs(tmp_path):
    p = Pilote(faux("Automatique"), OPT, tmp_path)
    for service, entite in (("lock.unlock", "lock.serrure_entree"), ("switch.turn_on", "climate.thermostat_salon"),
                            ("switch.turn_on", "lock.serrure_entree"), ("switch.turn_on", "switch.autre_appareil")):
        assert await p.executer(MIDI, {"routine": "chauffe_eau", "texte": "x", "etapes": [{"service": service, "entite": entite}]}) is None
    assert not [a for a in p.ha.appels if a[0] in ("lock.unlock", "switch.turn_on")]


async def test_reprise_memoire_0_1_0(tmp_path):
    (tmp_path / "memoire.json").write_text(json.dumps({"strategies": {"chauffe_eau": {"demarrages": 2}}, "propositions": [], "compteur": 5}))
    p = Pilote(faux(), OPT, tmp_path)
    assert p.mem["routines"]["chauffe_eau"]["demarrages"] == 2 and p.mem["pilotes"] == {}


def test_programmations_observees_et_chocs():
    from routines import programmations_observees
    def l(jour, h, m, etat="on", e="switch.1_filtration", **ctx):
        return {"entity_id": e, "name": "Filtration", "state": etat, "when": datetime(2026, 11, jour, h, m, tzinfo=PARIS).isoformat(), **ctx}
    lignes = [l(j, 1, 0 + j % 2) for j in (24, 25, 26)] + [l(j, 2, 5, "off") for j in (24, 25)] \
        + [l(j, 8, 11, "on", "switch.ce", context_user_id="abc") for j in (24, 25, 26)] \
        + [l(j, 6, 0, "off", "switch.ce", context_domain="automation") for j in (24, 25, 26)]
    p = programmations_observees(lignes)
    assert p == [{"entite": "switch.1_filtration", "nom": "Filtration", "etat": "on", "heure": "01:00", "jours": 3}]
    prog = [{"entite": "switch.chauffe_eau_interrupteur_1", "nom": "Chauffe-eau", "etat": "on", "heure": "22:00", "jours": 7}]
    chocs = analyser_chocs([ChauffeEau(DEFAUTS)], {}, prog)
    c = next(c for c in chocs if "chauffe_eau" in c["routines"] and c["exterieur"])
    # depuis le 30/11/2026 la routine chauffe elle-même la nuit : le programme Tuya n'est plus voulu, il est à supprimer
    assert c["gagnant"] is None and c["noms"][1] == "Programmation « Chauffe-eau »" and not c["prevu"]
    assert not analyser_chocs([Presence(DEFAUTS)], {}, [{**prog[0], "entite": "climate.maison_room_0_climatisation"}])[-1]["prevu"]
    assert next(c for c in chocs if "jour_rouge" in c["routines"] and c["exterieur"])["gagnant"] is None
    # Jour rouge l'emporte sur Puissance maximale (Grégory, 30/11/2026) : plus d'égalité entre les deux délestages
    etats = {"input_text.ordre_de_delestage_1": {"state": "switch.chauffe_eau_interrupteur_1,climate.chambre_apolline"}}
    c = next(c for c in analyser_chocs([], etats) if set(c["routines"]) == {"jour_rouge", "puissance_maximale"})
    assert c["gagnant"] == "jour_rouge" and c["appareils"] == ["climate.chambre_apolline", "switch.chauffe_eau_interrupteur_1"]


async def test_boucle_releve_programmations(tmp_path):
    ha = faux()
    async def carnet(debut, fin):
        return [{"entity_id": "switch.ce", "name": "Chauffe-eau", "state": "on", "when": datetime(2026, 6, j, 22, 0, tzinfo=PARIS).isoformat()} for j in (25, 26, 27)]
    ha.carnet = carnet
    p = Pilote(ha, OPT, tmp_path)
    await p.cycle(MIDI)
    a = ha.publie["sensor.gm_pilote"][1]
    assert a["programmations"][0]["heure"] == "22:00"
    assert any(c["exterieur"] and "chauffe_eau" in c["routines"] for c in a["chocs"])


async def test_rapport_des_groupes_sur_des_journees_entieres(tmp_path):
    """Grégory (13/12/2026) : orientations un peu différentes → rapport sur des journées entières, 30 dernières."""
    ha = faux()
    ha.e["input_number.rapport_groupe_2_groupe_5"] = {"entity_id": "input_number.rapport_groupe_2_groupe_5", "state": "0.5"}
    p = Pilote(ha, OPT, tmp_path)
    p.etats = await ha.etats()
    e = p.etats

    async def journee(jour, w5, w2, trou_min=0):
        debut = datetime(2026, 12, jour, 9, 0, tzinfo=PARIS)
        for i in range(8 * 60 * 2):                       # 8 h de soleil, un relevé toutes les 30 s
            muet = i < trou_min * 2
            e["sensor.groupe_5_panneaux_puissance"] = {"state": "unavailable" if muet else str(w5)}
            e["sensor.groupe_2_panneaux_puissance"] = {"state": str(w2)}
            await p.apprendre_rapport(debut + timedelta(seconds=30 * i))
    await journee(1, 500, 150)                             # 4 kWh / 1,2 kWh
    await journee(2, 250, 100)                             # 2 kWh / 0,8 kWh
    await journee(3, 600, 150, trou_min=45)                # groupe 5 muet 45 min : journée écartée
    await journee(4, 400, 160)                             # 3,2 kWh / 1,28 kWh
    assert [x["jour"] for x in p.mem["rapport"]["jours"]] == ["2026-12-01", "2026-12-02"]
    assert not [a for a in ha.appels if a[0] == "input_number.set_value"]       # moins de 3 journées : rien
    await p.apprendre_rapport(datetime(2026, 12, 5, 9, 0, tzinfo=PARIS))       # clôture du 4 : 3 journées
    assert ("input_number.set_value", {"entity_id": "input_number.rapport_groupe_2_groupe_5", "value": 0.36}) in ha.appels   # 3,28 / 9,2
    assert "sur 3 journées entières" in p.fichier_journal.read_text()


async def test_publication_seulement_si_changement_et_nettoyage_de_nuit(tmp_path):
    ha = faux()
    p = Pilote(ha, OPT, tmp_path)
    publications = []
    vrai = ha.publier
    async def compter(entite, etat, attributs):
        publications.append(attributs.get("dernier_tour")); await vrai(entite, etat, attributs)
    ha.publier = compter
    for m in range(0, 9):                                   # 9 cycles de 1 min, rien ne change
        await p.cycle(MIDI + timedelta(minutes=m), avec_routines=False)
    assert len(publications) == 1
    await p.cycle(MIDI + timedelta(minutes=11), avec_routines=False)   # signe de vie au bout de 10 min
    assert len(publications) == 2
    p.erreur = "compteur de la maison indisponible"                    # un changement : publié tout de suite
    await p.publier(MIDI + timedelta(minutes=12))
    assert len(publications) == 3
    # nettoyage : une fois par nuit, après 3 h 30, règles de purge de la PAC et de GM Pilote
    await p.nettoyer(datetime(2026, 7, 2, 3, 0, tzinfo=PARIS))
    assert not [a for a in ha.appels if a[0] == "recorder.purge_entities"]
    await p.nettoyer(datetime(2026, 7, 2, 3, 31, tzinfo=PARIS))
    await p.nettoyer(datetime(2026, 7, 2, 9, 0, tzinfo=PARIS))
    purges = [a[1] for a in ha.appels if a[0] == "recorder.purge_entities"]
    assert len(purges) == 2 and purges[0]["keep_days"] == 3 and "climate.maison_room_*" in purges[0]["entity_globs"]
    assert purges[1] == {"entity_globs": ["sensor.gm_pilote"], "keep_days": 2}


async def test_un_appareil_sans_reponse_ne_bloque_pas_les_autres(tmp_path):
    """Jour rouge du 07/12/2026 : le radiateur Apolline (≈ 25 s) bloquait toute la remise en état de 22 h."""
    class HA:
        def __init__(self):
            self.appels = []

        async def appeler(self, service, donnees):
            if donnees["entity_id"] == "climate.lent":
                raise TimeoutError
            self.appels.append((service, donnees["entity_id"]))
    ha = HA()
    p = Pilote(ha, OPT, tmp_path)
    p.etats, p.controler = {}, lambda *a: None
    r = await p.executer(MIDI, {"routine": "chauffe_eau", "texte": "fin", "cle": "ce_arret", "etapes": [
        {"service": "switch.turn_off", "entite": "switch.ce"}, {"service": "climate.set_temperature", "entite": "climate.lent", "donnees": {"temperature": 13}},
        {"service": "switch.turn_on", "entite": "switch.autre"}]})
    assert r and ha.appels == [("switch.turn_off", "switch.ce"), ("switch.turn_on", "switch.autre")]
    assert "sans réponse de climate.lent (le reste est fait)" in p.fichier_journal.read_text()


async def test_revenir_sur_une_decision_pendant_24_h(tmp_path):
    """Telegram (Grégory, 11/12/2026) : proposition expirée puis faite quand même, annulée puis refaite ; refusée puis faite
    quand même ; au-delà de 24 h, plus rien. Chaque histoire garde le même « fil »."""
    ha = faux()
    p = Pilote(ha, OPT, tmp_path)
    for m in (0, 1, 2, 3):
        await p.cycle(MIDI + timedelta(minutes=m))
    prop = ha.publie["sensor.gm_pilote"][1]["propositions"][0]
    ha.e["sensor.reseau"]["state"] = "-300"               # le surplus retombe : pas de nouvelle proposition
    await p.cycle(MIDI + timedelta(minutes=20))           # 15 min sans réponse : expirée, gardée dans « passees »
    attrs = ha.publie["sensor.gm_pilote"][1]
    assert not attrs["propositions"] and attrs["passees"][0]["id"] == prop["id"] and attrs["passees"][0]["etat"] == "expiree"
    ha.e["input_text.gm_pilote_decision"]["state"] = f"accepter:{prop['id']}"
    await p.cycle(MIDI + timedelta(minutes=40))
    attrs = ha.publie["sensor.gm_pilote"][1]
    assert ha.e["switch.ce"]["state"] == "on" and not attrs["passees"]
    fait = attrs["journal"][0]
    assert fait["texte"].startswith("Fait quand même") and fait["fil"] == prop["id"] and fait["action"] and fait["inverse"]
    ha.e["input_text.gm_pilote_decision"]["state"] = f"annuler:{fait['id']}"
    await p.cycle(MIDI + timedelta(minutes=41))
    annul = ha.publie["sensor.gm_pilote"][1]["journal"][0]
    assert ha.e["switch.ce"]["state"] == "off" and annul["annule"] == fait["id"] and annul["fil"] == prop["id"]
    ha.e["input_text.gm_pilote_decision"]["state"] = f"refaire:{annul['id']}"   # l'identifiant de la ligne « Annulé » suffit
    await p.cycle(MIDI + timedelta(minutes=42))
    refait = ha.publie["sensor.gm_pilote"][1]["journal"][0]
    assert ha.e["switch.ce"]["state"] == "on" and refait["refait"] == fait["id"] and refait["fil"] == prop["id"]
    assert refait["texte"].startswith("Refait :") and "Fait quand même" not in refait["texte"]
    ha.e["input_text.gm_pilote_decision"]["state"] = f"refaire:{fait['id']}"    # déjà refaite : ignoré
    await p.cycle(MIDI + timedelta(minutes=43))
    assert ha.publie["sensor.gm_pilote"][1]["journal"][0]["id"] == refait["id"]


async def test_refusee_puis_faite_quand_meme_et_limite_de_24_h(tmp_path):
    ha = faux()
    p = Pilote(ha, OPT, tmp_path)
    for m in (0, 1, 2, 3):
        await p.cycle(MIDI + timedelta(minutes=m))
    prop = ha.publie["sensor.gm_pilote"][1]["propositions"][0]
    ha.e["input_text.gm_pilote_decision"]["state"] = f"refuser:{prop['id']}"
    await p.cycle(MIDI + timedelta(minutes=4))
    attrs = ha.publie["sensor.gm_pilote"][1]
    assert attrs["passees"][0]["etat"] == "refusee" and attrs["journal"][0]["fil"] == prop["id"] and ha.e["switch.ce"]["state"] == "off"
    # 25 h plus tard : la proposition n'est plus rattrapable
    ha.e["input_text.gm_pilote_decision"]["state"] = f"accepter:{prop['id']}"
    ha.e["sensor.reseau"]["state"] = "500"
    await p.cycle(MIDI + timedelta(hours=25))
    assert ha.e["switch.ce"]["state"] == "off" and not ha.publie["sensor.gm_pilote"][1]["passees"]


async def test_appareils_ajoutes_et_retires_signales(tmp_path):
    """Demande de Grégory (13/12/2026) : GM Home signale les appareils ajoutés ou retirés."""
    class HA:
        def __init__(self):
            self.appareils, self.appels = {}, []

        async def rendre(self, modele):
            if "integration_entities" in modele:
                return "switch.une_prise"
            return json.dumps(self.appareils)

        async def appeler(self, service, donnees):
            self.appels.append((service, donnees))
    ha = HA()
    p = Pilote(ha, OPT, tmp_path)
    p.etats = {}
    ha.appareils = {"a": ["Radiateur Ninon", "Chambre Ninon", "SONOFF", "TH16R2"], "b": ["Groupe 5 panneaux", None, "Tuya", None]}
    await p.relever_appareils(MIDI)                                  # premier relevé : référence, rien à signaler
    assert not p.mem.get("appareils_recents")
    ha.appareils = {"a": ha.appareils["a"], "c": ["Groupe 5 panneaux", None, "Tuya", "Nous A6M"],   # même nom : remplacée, pas retirée
                    "d": [" Chauffage Salle de bain de l'étage", "Salle de bain de l'étage", "Tuya", "  (unsupported)"],
                    "e": [" Chauffage Salle de bain de l'étage", "Salle de bain de l'étage", "Tuya", None]}   # Tuya + Xtend Tuya : un seul
    await p.relever_appareils(MIDI + timedelta(minutes=30))           # moins d'une heure : pas de relevé
    assert not p.mem.get("appareils_recents")
    await p.relever_appareils(MIDI + timedelta(hours=1))
    r = p.mem["appareils_recents"]
    assert [(x["quoi"], x["nom"]) for x in r] == [("ajoute", "Groupe 5 panneaux"), ("ajoute", "Chauffage Salle de bain de l'étage")]
    texte = p.fichier_journal.read_text()
    assert "Nouvel appareil : Chauffage Salle de bain de l'étage (Tuya), pièce Salle de bain de l'étage" in texte and "appareil_ajoute" in texte
    ha.appareils = {"c": ha.appareils["c"]}
    await p.relever_appareils(MIDI + timedelta(hours=2))
    assert [x["nom"] for x in p.mem["appareils_recents"] if x["quoi"] == "retire"] == ["Radiateur Ninon", "Chauffage Salle de bain de l'étage"]
    # plus jamais de rechargement la nuit (19/12/2026 : énergie du compteur figée) ; seulement sur demande
    await p.relever_appareils(datetime(2026, 7, 2, 3, 41, tzinfo=PARIS))
    assert not [a for a in ha.appels if a[0] == "homeassistant.reload_config_entry"]
    p.etats = {"input_text.gm_pilote_decision": {"state": "rechercher:appareils"}}
    await p.lire_decision(MIDI)
    assert len([a for a in ha.appels if a[0] == "homeassistant.reload_config_entry"]) == 3


async def test_compteur_fige_apres_une_recherche_d_appareils(tmp_path):
    class HA:
        appels = []

        async def rendre(self, modele):
            return "switch.une_prise"

        async def appeler(self, service, donnees):
            self.appels.append(service)
    p = Pilote(HA(), OPT, tmp_path)
    p.etats = {"sensor.compteur_maison_energie_totale": {"state": "9490.84"}, "sensor.reseau": {"state": "1800"}}
    await p.rechercher_appareils(MIDI, "demande de Grégory")
    await p.verifier_compteur(MIDI + timedelta(minutes=10))             # trop tôt
    assert "mesure_figee" not in p.fichier_journal.read_text()
    await p.verifier_compteur(MIDI + timedelta(minutes=15))
    assert "mesure figée" in p.fichier_journal.read_text() and not p.mem.get("verif_compteur")
    # énergie qui avance : rien
    await p.rechercher_appareils(MIDI + timedelta(hours=1), "demande de Grégory")
    p.etats["sensor.compteur_maison_energie_totale"] = {"state": "9491.30"}
    await p.verifier_compteur(MIDI + timedelta(hours=1, minutes=16))
    assert p.fichier_journal.read_text().count("mesure figée") == 1
