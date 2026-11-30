"""Tests de GM Pilote (python3 -m pytest tests/) : stratégie du chauffe-eau et boucle avec un faux Home Assistant."""
import os, sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gm_pilote"))
from strategies import ChauffeEau  # noqa: E402
from pilote import Pilote  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
MIDI = datetime(2026, 7, 1, 12, 0, tzinfo=PARIS)


def obs(**k):
    base = dict(entite="switch.ce", chauffe_eau_on=False, chauffe_eau_puissance=0.0, puissance_reseau=0.0,
                heures_creuses=False, tempo="Bleu", delestage_en_cours=False, jour_rouge_actif=False)
    return {**base, **k}


def derouler(strat, mem, reg, etapes):
    """etapes : liste de (minutes depuis midi, observations) → décisions de la dernière étape"""
    d = []
    for minute, o in etapes:
        d = strat.decider(o, mem, reg, MIDI + timedelta(minutes=minute))
    return d


def types(d):
    return [(x["type"], x.get("cle")) for x in d if x["type"] != "noter"]


AUTO = {"mode": "Automatique", "import_accepte": 500, "demarrages_max": 4}
PROPOSER = {**AUTO, "mode": "Me proposer"}


def test_surplus_confirme_3_min_allume_en_automatique():
    s, mem = ChauffeEau(), {}
    assert ("agir", "ce_solaire") not in types(derouler(s, mem, AUTO, [(0, obs(puissance_reseau=-2000)), (2, obs(puissance_reseau=-2000))]))
    d = derouler(s, mem, AUTO, [(3, obs(puissance_reseau=-2000))])
    assert ("agir", "ce_solaire") in types(d)


def test_surplus_insuffisant_ou_interrompu():
    s, mem = ChauffeEau(), {}
    # 2200 - 500 + 200 = 1900 W d'export nécessaires
    assert ("agir", "ce_solaire") not in types(derouler(s, mem, AUTO, [(m, obs(puissance_reseau=-1800)) for m in range(6)]))
    mem = {}
    d = derouler(s, mem, AUTO, [(0, obs(puissance_reseau=-2000)), (2, obs(puissance_reseau=100)), (4, obs(puissance_reseau=-2000))])
    assert ("agir", "ce_solaire") not in types(d)


def test_me_proposer_propose_au_lieu_d_agir():
    s, mem = ChauffeEau(), {}
    d = derouler(s, mem, PROPOSER, [(0, obs(puissance_reseau=-2500)), (3, obs(puissance_reseau=-2500))])
    assert ("proposer", "ce_solaire") in types(d)
    d = derouler(s, mem, PROPOSER, [(4, obs(puissance_reseau=300))])
    assert ("retirer", "ce_solaire") in types(d)


def test_desactive_ne_fait_rien():
    s, mem = ChauffeEau(), {}
    d = derouler(s, mem, {**AUTO, "mode": "Désactivé"}, [(m, obs(puissance_reseau=-3000)) for m in range(5)])
    assert not [x for x in d if x["type"] in ("agir", "proposer")]


def test_garde_fous_delestage_et_demarrages():
    s = ChauffeEau()
    for k in ("delestage_en_cours", "jour_rouge_actif"):
        d = derouler(s, {}, AUTO, [(m, obs(puissance_reseau=-3000, **{k: True})) for m in range(5)])
        assert ("agir", "ce_solaire") not in types(d)
    mem = {"jour": MIDI.date().isoformat(), "demarrages": 4}
    assert ("agir", "ce_solaire") not in types(derouler(s, mem, AUTO, [(m, obs(puissance_reseau=-3000)) for m in range(5)]))


def test_arret_sur_import_apres_marche_minimale_et_pas_avant():
    s, mem = ChauffeEau(), {}
    d = derouler(s, mem, AUTO, [(0, obs(puissance_reseau=-2500)), (3, obs(puissance_reseau=-2500))])
    s.executee(next(x for x in d if x.get("cle") == "ce_solaire"), mem, MIDI + timedelta(minutes=3))
    on = dict(chauffe_eau_on=True, chauffe_eau_puissance=2200.0)
    # nuage à 4 min : import, mais marche minimale de 10 min
    assert ("agir", "ce_arret") not in types(derouler(s, mem, AUTO, [(4, obs(puissance_reseau=900, **on)), (8, obs(puissance_reseau=900, **on))]))
    d = derouler(s, mem, AUTO, [(13, obs(puissance_reseau=900, **on))])
    assert ("agir", "ce_arret") in types(d)
    s.executee(next(x for x in d if x.get("cle") == "ce_arret"), mem, MIDI + timedelta(minutes=13))
    assert not mem["solaire"]
    # 10 min d'arrêt minimal avant de redémarrer
    assert ("agir", "ce_solaire") not in types(derouler(s, mem, AUTO, [(14, obs(puissance_reseau=-3000)), (18, obs(puissance_reseau=-3000))]))


def test_arret_toujours_automatique_meme_en_me_proposer_et_ballon_chaud():
    s, mem = ChauffeEau(), {"solaire": True, "solaire_depuis": MIDI.isoformat()}
    d = derouler(s, mem, PROPOSER, [(1, obs(chauffe_eau_on=True, chauffe_eau_puissance=0.0, puissance_reseau=-2000)),
                                    (4, obs(chauffe_eau_on=True, chauffe_eau_puissance=0.0, puissance_reseau=-2000))])
    assert ("agir", "ce_arret") in types(d)
    assert "eau chaude" in next(x for x in d if x.get("cle") == "ce_arret")["texte"]


def test_jour_rouge_arret_immediat():
    s, mem = ChauffeEau(), {"solaire": True, "solaire_depuis": MIDI.isoformat()}
    on = dict(chauffe_eau_on=True, chauffe_eau_puissance=2200.0, tempo="Rouge")
    d = derouler(s, mem, AUTO, [(1, obs(puissance_reseau=200, **on)), (4, obs(puissance_reseau=200, **on))])
    assert ("agir", "ce_arret") in types(d)


def test_relais_aux_heures_creuses_sans_couper():
    s, mem = ChauffeEau(), {"solaire": True, "solaire_depuis": MIDI.isoformat()}
    d = derouler(s, mem, AUTO, [(1, obs(chauffe_eau_on=True, chauffe_eau_puissance=2200.0, heures_creuses=True, puissance_reseau=2500))])
    assert not [x for x in d if x["type"] == "agir"] and not mem["solaire"]


def test_garantie_heures_creuses():
    s, mem = ChauffeEau(), {}
    hc = dict(heures_creuses=True, puissance_reseau=300)
    assert ("agir", "ce_garantie") not in types(derouler(s, mem, AUTO, [(0, obs(**hc)), (10, obs(**hc))]))
    d = derouler(s, mem, AUTO, [(16, obs(**hc))])
    assert ("agir", "ce_garantie") in types(d)
    s.executee(next(x for x in d if x.get("cle") == "ce_garantie"), mem, MIDI)
    assert ("agir", "ce_garantie") not in types(derouler(s, mem, AUTO, [(20, obs(**hc))]))
    # chauffe-eau déjà en marche (programme Tuya) : rien
    assert ("agir", "ce_garantie") not in types(derouler(ChauffeEau(), {}, AUTO, [(0, obs(chauffe_eau_on=True, **hc)), (16, obs(chauffe_eau_on=True, **hc))]))


# ---------- boucle complète avec un faux Home Assistant ----------
class FauxHA:
    def __init__(self, etats):
        self.e, self.appels, self.publie = {k: {"entity_id": k, "state": v} for k, v in etats.items()}, [], {}

    async def etats(self):
        return {k: dict(v) for k, v in self.e.items()}

    async def appeler(self, service, donnees):
        self.appels.append((service, donnees))
        if service == "input_text.set_value":
            self.e[donnees["entity_id"]]["state"] = donnees["value"]
        if service in ("switch.turn_on", "switch.turn_off"):
            self.e[donnees["entity_id"]]["state"] = "on" if service.endswith("on") else "off"

    async def publier(self, entite, etat, attributs):
        self.publie[entite] = (etat, attributs)


OPTIONS = {"chauffe_eau_interrupteur": "switch.ce", "chauffe_eau_puissance": "sensor.ce_p", "puissance_reseau": "sensor.reseau",
           "heures_creuses": "binary_sensor.hc", "couleur_tempo": "sensor.tempo"}


def faux(mode):
    return FauxHA({"switch.ce": "off", "sensor.ce_p": "0", "sensor.reseau": "-2600", "binary_sensor.hc": "off",
                   "sensor.tempo": "Bleu", "input_select.strategie_chauffe_eau": mode, "input_text.gm_pilote_decision": "",
                   "input_text.delestage_en_cours": "", "input_boolean.delestage_jour_rouge_actif": "off"})


async def test_boucle_proposer_accepter_puis_annuler(tmp_path):
    ha = faux("Me proposer")
    p = Pilote(ha, OPTIONS, tmp_path)
    for m in (0, 1, 2, 3):
        await p.cycle(MIDI + timedelta(minutes=m))
    props = ha.publie["sensor.gm_pilote"][1]["propositions"]
    assert len(props) == 1 and ha.e["switch.ce"]["state"] == "off"
    ha.e["input_text.gm_pilote_decision"]["state"] = f"accepter:{props[0]['id']}"
    await p.cycle(MIDI + timedelta(minutes=4))
    assert ha.e["switch.ce"]["state"] == "on" and ha.e["input_text.gm_pilote_decision"]["state"] == ""
    attrs = ha.publie["sensor.gm_pilote"][1]
    assert not attrs["propositions"] and attrs["strategies"]["chauffe_eau"]["en_cours"]
    action = next(x for x in attrs["journal"] if x["inverse"])
    ha.e["input_text.gm_pilote_decision"]["state"] = f"annuler:{action['id']}"
    await p.cycle(MIDI + timedelta(minutes=5))
    assert ha.e["switch.ce"]["state"] == "off"
    assert attrs is not ha.publie["sensor.gm_pilote"][1] and ha.publie["sensor.gm_pilote"][1]["journal"][0]["annule"] == action["id"]
    # mémoire gardée sur disque : un redémarrage de l'extension ne perd rien
    assert Pilote(ha, OPTIONS, tmp_path).mem["strategies"]["chauffe_eau"]["refus_jusqu"]


async def test_boucle_automatique_et_entite_absente(tmp_path):
    ha = faux("Automatique")
    p = Pilote(ha, OPTIONS, tmp_path)
    for m in (0, 3):
        await p.cycle(MIDI + timedelta(minutes=m))
    assert ha.e["switch.ce"]["state"] == "on"
    assert ("logbook.log" in [a[0] for a in ha.appels])
    # réglage absent dans Home Assistant → Désactivé
    ha2 = faux("Automatique"); del ha2.e["input_select.strategie_chauffe_eau"]
    p2 = Pilote(ha2, OPTIONS, tmp_path / "b")
    for m in (0, 3, 6):
        await p2.cycle(MIDI + timedelta(minutes=m))
    assert ha2.e["switch.ce"]["state"] == "off"


async def test_garde_fous_communs(tmp_path):
    p = Pilote(faux("Automatique"), OPTIONS, tmp_path)
    for service, entite in (("lock.unlock", "lock.serrure_entree"), ("switch.turn_on", "climate.thermostat_salon"),
                            ("switch.turn_on", "lock.serrure_entree")):
        assert await p.executer(MIDI, {"strategie": "chauffe_eau", "service": service, "entite": entite, "texte": "x"}) is None
    assert not [a for a in p.ha.appels if a[0] in ("lock.unlock", "switch.turn_on")]
