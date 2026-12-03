"""PAC Atlantic en programmation (décisions de Grégory, 01/12/2026) : une routine passe la zone en manuel le temps de la
routine et remet l'état exact d'avant ; programmation revenue → consigne remise ; geste de Grégory → respecté pendant la
durée de dérogation (réglage, 2 h par défaut), puis consigne de la routine ; durée recopiée dans les zones de la PAC."""
import json, os, sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gm_pilote"))
from fiches import JOUR_ROUGE, PRECHAUFFAGE, FicheRoutine  # noqa: E402
from routines import Presence, compagnon_prog, maintenir  # noqa: E402
from pilote import DEFAUTS, Pilote  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
Z, P = "climate.maison_room_0_climatisation", "switch.maison_room_0_mode_prog"
OPT = {**DEFAUTS, "zones_pac": [Z], "pac_absence": "switch.pac_absence"}
INV = {Z: {"nom": "PAC Chambre", "piece": "Chambre", "etage": None, "type": "pac"}}


def t(h, m=0, j=2):
    return datetime(2026, 12, j, h, m, tzinfo=PARIS)


def etats(hvac="heat", temp=20.0, prog="on", tel="not_home"):
    return {Z: {"state": hvac, "attributes": {"temperature": temp, "preset_mode": "prog" if prog == "on" else "none", "min_temp": 16, "max_temp": 30}},
            P: {"state": prog}, "input_text.telephones_presence": {"state": "device_tracker.fold"}, "device_tracker.fold": {"state": tel},
            "switch.pac_absence": {"state": "off"}, "input_boolean.mode_location": {"state": "off"}}


def obs(**k):
    return {"etats": etats(**k), "heures_creuses": False, "tempo": "Bleu", "tempo_demain": "Rouge", "delestage_en_cours": False,
            "jour_rouge_actif": False, "duree_derogation_h": 2, "presence": {"vide": False}, "modes": set(), "en_cours": set(), "temperatures": {}}


def test_compagnon():
    assert compagnon_prog(Z) == P and compagnon_prog("climate.chambre_apolline") is None


def test_presence_passe_en_manuel_maintient_et_remet_la_programmation():
    r, mem, reg = Presence(OPT), {}, {"mode": "Automatique", "delai_min": 30, "courte": 16, "longue_h": 12}
    r.decider(obs(), mem, reg, t(9))
    d = r.decider(obs(), mem, reg, t(9, 31))
    b = next(x for x in d if x.get("cle") == "pr_baisse")
    assert b["etapes"] == [{"service": "switch.turn_off", "entite": P}, {"service": "climate.set_temperature", "entite": Z, "donnees": {"temperature": 16.0}}]
    r.executee(b, mem, t(9, 31))
    # 2 h plus tard la PAC a repris sa programmation d'elle-même → consigne remise aussitôt (après le délai de grâce)
    d = r.decider(obs(temp=20.0, prog="on"), mem, reg, t(11, 40))
    m = next(x for x in d if x.get("cle") == "maintien")
    assert m["type"] == "agir" and {"service": "switch.turn_off", "entite": P} in m["etapes"] and "programmation" in m["texte"]
    r.executee(m, mem, t(11, 40))
    # Grégory monte à 19 °C à la main (zone en manuel) : respecté 2 h, puis 16 °C revient
    assert not [x for x in r.decider(obs(temp=19.0, prog="off"), mem, reg, t(12, 0)) if x.get("cle") == "maintien"]
    assert not [x for x in r.decider(obs(temp=19.0, prog="off"), mem, reg, t(13, 50)) if x.get("cle") == "maintien"]
    m = next(x for x in r.decider(obs(temp=19.0, prog="off"), mem, reg, t(14, 1)) if x.get("cle") == "maintien")
    assert m["etapes"] == [{"service": "climate.set_temperature", "entite": Z, "donnees": {"temperature": 16.0}}] and "dérogation de 2 h" in m["texte"]
    r.executee(m, mem, t(14, 1))
    # retour : état exact d'avant (programmation)
    y = next(x for x in r.decider(obs(temp=16.0, prog="off", tel="home"), mem, reg, t(18)) if x.get("cle") == "pr_retour")
    assert y["etapes"] == [{"service": "climate.set_hvac_mode", "entite": Z, "donnees": {"hvac_mode": "heat"}}, {"service": "switch.turn_on", "entite": P}]


def test_zone_deja_en_manuel_retrouve_sa_consigne_manuelle():
    r, mem, reg = Presence(OPT), {}, {"mode": "Automatique", "delai_min": 30, "courte": 16, "longue_h": 12}
    r.decider(obs(prog="off", temp=19.0), mem, reg, t(9))
    b = next(x for x in r.decider(obs(prog="off", temp=19.0), mem, reg, t(9, 31)) if x.get("cle") == "pr_baisse")
    assert b["etapes"] == [{"service": "climate.set_temperature", "entite": Z, "donnees": {"temperature": 16.0}}]   # déjà en manuel
    r.executee(b, mem, t(9, 31))
    y = next(x for x in r.decider(obs(prog="off", temp=16.0, tel="home"), mem, reg, t(12)) if x.get("cle") == "pr_retour")
    assert {"service": "climate.set_temperature", "entite": Z, "donnees": {"temperature": 19.0}} in y["etapes"]
    assert not any(e["service"] == "switch.turn_on" for e in y["etapes"])


def test_prechauffage_en_manuel_puis_programmation():
    r, mem = FicheRoutine(PRECHAUFFAGE, OPT, INV), {}
    o = obs(); o["presence"] = {"vide": False}
    x = next(x for x in r.decider(o, mem, {"mode": "Automatique"}, t(2, 0, 3)) if x.get("cle") == "debut")
    assert x["etapes"][0] == {"service": "switch.turn_off", "entite": P} and x["etapes"][1]["donnees"] == {"temperature": 21.5}
    r.executee(x, mem, t(2, 0, 3))
    # 2 h de dérogation passées : la programmation n'a pas pu reprendre (zone en manuel) ; si elle revenait, consigne remise
    m = [x for x in r.decider(obs(temp=20.0, prog="on"), mem, {"mode": "Automatique"}, t(4, 5, 3)) if x.get("cle") == "maintien"]
    assert m and m[0]["etapes"][-1]["donnees"] == {"temperature": 21.5}
    f = next(x for x in r.decider(obs(temp=21.5, prog="off"), mem, {"mode": "Automatique"}, t(5, 50, 3)) if x.get("cle") == "fin")
    assert f["etapes"][-1] == {"service": "switch.turn_on", "entite": P}


def test_jour_rouge_recoupe_apres_la_derogation_mais_pas_le_garde_fou():
    r, mem, reg = FicheRoutine({**JOUR_ROUGE, "mode": "Automatique"}, OPT, INV), {}, {"mode": "Automatique"}
    o = obs(); o["tempo"] = "Rouge"
    x = next(x for x in r.decider(o, mem, reg, t(6, 0, 3)) if x.get("cle") == "debut")
    r.executee(x, mem, t(6, 0, 3))
    o = obs(hvac="heat", temp=21.0, prog="off"); o["tempo"] = "Rouge"          # rallumée à la main à 9 h
    assert not [x for x in r.decider(o, mem, reg, t(9, 0, 3)) if x.get("cle") == "maintien"]
    m = next(x for x in r.decider(o, mem, reg, t(11, 5, 3)) if x.get("cle") == "maintien")
    assert m["etapes"] == [{"service": "climate.set_hvac_mode", "entite": Z, "donnees": {"hvac_mode": "off"}}]
    # garde-fou : pièce à 14 °C → chauffe à 16 °C, qui devient la consigne à maintenir (pas recoupée)
    mem2, o = {}, obs()
    o["tempo"] = "Rouge"
    x = next(x for x in r.decider(o, mem2, reg, t(6, 0, 3)) if x.get("cle") == "debut")
    r.executee(x, mem2, t(6, 0, 3))
    o = obs(hvac="off", prog="off"); o.update(tempo="Rouge", temperatures={"Chambre": 14.0})
    g = next(x for x in r.decider(o, mem2, reg, t(8, 0, 3)) if x.get("cle") == "garde_fou")
    r.executee(g, mem2, t(8, 0, 3))
    o = obs(hvac="heat", temp=16.0, prog="off"); o.update(tempo="Rouge", temperatures={"Chambre": 15.0})
    assert not [x for x in r.decider(o, mem2, reg, t(11, 0, 3)) if x.get("cle") == "maintien"]


async def test_duree_de_derogation_recopiee_et_interrupteur_prog_permis(tmp_path):
    from test_fiches import faux
    ha = faux()
    ha.e.update({"input_number.duree_derogation_pac": {"entity_id": "input_number.duree_derogation_pac", "state": "3.0"},
                 "number.maison_room_0_duree_delegation_z1": {"entity_id": "number.maison_room_0_duree_delegation_z1", "state": "2.0"}})
    p = Pilote(ha, {"zones_pac": [Z]}, tmp_path)
    p.etats = await ha.etats()
    await p.recopier_derogation(t(12))
    assert ("number.set_value", {"entity_id": "number.maison_room_0_duree_delegation_z1", "value": 3.0}) in ha.appels
    assert p.duree_derogation() == 3.0 and p.observations()["duree_derogation_h"] == 3.0
    pres = p._routine("presence")
    assert p.controler(pres, [{"service": "switch.turn_off", "entite": P}]) is None
    assert p.controler(pres, [{"service": "switch.turn_off", "entite": "switch.maison_room_9_mode_prog"}]) is not None


def _obs_nuit(**k):
    o = obs(**k)
    o["etats"]["input_datetime.presence_nuit_debut"] = {"state": "23:00:00"}
    o["etats"]["input_datetime.presence_nuit_fin"] = {"state": "07:00:00"}
    return o


def test_alertes_de_depart_et_de_retour_meme_sans_action():
    r, mem, reg = Presence(OPT), {}, {"mode": "Me proposer", "delai_min": 30, "courte": 16, "longue_h": 12}
    r.decider(_obs_nuit(hvac="off"), mem, reg, t(9))
    d = r.decider(_obs_nuit(hvac="off"), mem, reg, t(9, 31))
    n = next(x for x in d if x.get("cle") == "depart")
    assert n["type"] == "noter" and n["texte"] == "Maison vide depuis 31 min : rien à baisser (zones de la PAC à l'arrêt)"
    assert not [x for x in r.decider(_obs_nuit(hvac="off"), mem, reg, t(10)) if x.get("cle") == "depart"]   # une seule fois
    d = r.decider(_obs_nuit(hvac="off", tel="home"), mem, reg, t(11, 22))
    assert next(x for x in d if x.get("cle") == "retour")["texte"] == "Retour à la maison (absence de 1 h 51 min depuis le départ constaté)"
    # zone qui chauffe, mode « Me proposer » : la note dit que la baisse est proposée
    mem = {}
    r.decider(_obs_nuit(), mem, reg, t(14, 40))
    d = r.decider(_obs_nuit(), mem, reg, t(15, 11))
    assert "baisse du chauffage proposée" in next(x for x in d if x.get("cle") == "depart")["texte"]


def test_plage_de_nuit_un_telephone_qui_s_eteint_n_est_pas_un_depart():
    r, mem, reg = Presence(OPT), {}, {"mode": "Automatique", "delai_min": 30, "courte": 16, "longue_h": 12}
    for h, m in ((23, 14), (23, 50), (2, 0)):
        d = r.decider(_obs_nuit(), mem, reg, t(h, m) if h >= 12 else t(h, m, 3))
        assert not [x for x in d if x.get("cle") in ("depart", "pr_baisse") and x["type"] != "retirer"]
    # à 7 h la plage est finie : le compte démarre (téléphone toujours éteint)
    r.decider(_obs_nuit(), mem, reg, t(7, 0, 3))
    assert [x for x in r.decider(_obs_nuit(), mem, reg, t(7, 31, 3)) if x.get("cle") == "depart"]
    # une absence commencée avant la nuit continue la nuit
    mem = {}
    r.decider(_obs_nuit(), mem, reg, t(22, 0))
    d = r.decider(_obs_nuit(), mem, reg, t(23, 30))
    assert [x for x in d if x.get("cle") == "pr_baisse"]


def _obs_decl(etat_decl, depuis, **k):
    o = _obs_nuit(**k)
    o["etats"]["input_boolean.absence_declaree"] = {"state": etat_decl, "last_changed": depuis.isoformat()}
    return o


def test_je_pars_depart_immediat_puis_retour_du_telephone():
    r, mem, reg = Presence(OPT), {}, {"mode": "Automatique", "delai_min": 30, "courte": 16, "longue_h": 12}
    # 9 h : « je pars » ; le téléphone est encore sur le Wi-Fi le temps de sortir → départ tout de suite, chauffage baissé
    d = r.decider(_obs_decl("on", t(9), tel="home"), mem, reg, t(9, 0))
    assert next(x for x in d if x.get("cle") == "depart")["texte"].startswith("Départ déclaré (« je pars ») : chauffage baissé")
    b = next(x for x in d if x.get("cle") == "pr_baisse"); r.executee(b, mem, t(9, 0))
    r.decider(_obs_decl("on", t(9)), mem, reg, t(9, 5))                  # téléphone parti
    d = r.decider(_obs_decl("on", t(9), tel="home"), mem, reg, t(11))     # revenu : fin de la déclaration + retour
    f = next(x for x in d if x.get("cle") == "declaration_fin")
    assert f["etapes"] == [{"service": "input_boolean.turn_off", "entite": "input_boolean.absence_declaree"}]
    assert [x for x in d if x.get("cle") == "pr_retour"] and [x for x in d if x.get("cle") == "retour"]
    r.executee(f, mem, t(11))
    r.decider(_obs_decl("off", t(11), tel="home"), mem, reg, t(11, 1))
    assert not mem.get("rentre_le")                                      # fin automatique : pas un « je suis rentré »


def test_je_pars_annule_si_le_telephone_reste_et_je_suis_rentre_sans_telephone():
    r, mem, reg = Presence(OPT), {}, {"mode": "Automatique", "delai_min": 30, "courte": 16, "longue_h": 12}
    r.decider(_obs_decl("on", t(9), tel="home"), mem, reg, t(9, 0))
    d = r.decider(_obs_decl("on", t(9), tel="home"), mem, reg, t(9, 16))
    assert "annulé" in next(x for x in d if x.get("cle") == "declaration_fin")["texte"]
    # « je suis rentré » alors que le téléphone (batterie vide) n'est pas sur le Wi-Fi : présent 12 h
    mem = {}
    r.decider(_obs_decl("on", t(14)), mem, reg, t(14, 0))
    r.decider(_obs_decl("on", t(14)), mem, reg, t(15, 0))
    d = r.decider(_obs_decl("off", t(18)), mem, reg, t(18, 0))
    assert [x for x in d if x.get("cle") == "retour"] and mem.get("rentre_le")
    assert not [x for x in r.decider(_obs_decl("off", t(18)), mem, reg, t(21, 0)) if x.get("cle") == "depart"]
