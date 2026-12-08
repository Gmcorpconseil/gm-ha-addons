"""Tests des fiches de routines (python3 -m pytest tests/) : sélecteurs, briques, vérification, cycle complet du
préchauffage avant un jour rouge (proposition à l'avance, action de nuit, remise en état), et boucle avec un faux HA."""
import json, os, sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gm_pilote"))
from fiches import PRECHAUFFAGE, FicheRoutine, plage, resoudre, type_appareil, verifier_fiche  # noqa: E402
from pilote import DEFAUTS, INTERDITS, Pilote  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
INV = {
    "climate.maison_room_0_climatisation": {"nom": "PAC Chambre", "piece": "Chambre", "etage": None, "type": "pac"},
    "climate.maison_room_3_climatisation": {"nom": "PAC Bureau", "piece": "Bureau", "etage": None, "type": "pac"},
    "climate.chambre_apolline": {"nom": "Radiateur Apolline", "piece": "Chambre Apolline", "etage": "Étage", "type": "radiateur"},
    "switch.radiateur_ninon": {"nom": "Radiateur Ninon", "piece": "Chambre Ninon", "etage": "Étage", "type": "radiateur"},
    "cover.volet_sejour": {"nom": "Volet Séjour", "piece": "Séjour", "etage": None, "type": "volet"},
}


def test_types_d_appareils():
    t = lambda e, n, p=None: type_appareil(e, n, p, INTERDITS)  # noqa: E731
    assert t("climate.maison_room_0_climatisation", "PAC Chambre") == "pac"
    assert t("climate.thermostat_salon", "Thermostat Salon") is None          # secours : jamais
    assert t("lock.serrure_entree", "Serrure") is None
    assert t("switch.radiateur_margaux_interrupteur", "Radiateur Margaux Interrupteur") == "radiateur"
    assert t("switch.maison_room_2_mode_eco", "PAC Salon Mode Eco") is None   # réglage de la PAC, pas un appareil
    assert t("switch.chauffage_sonoff_1000a9271b", "PAC piscine (marche/arrêt)", "Piscine") == "piscine"
    assert t("switch.chauffe_eau_interrupteur_1", "Chauffe-eau Interrupteur 1") == "chauffe-eau"
    assert t("switch.camera_bureau_detection", "Caméra Bureau Détection de mouvement") is None
    assert t("switch.groupe_5_panneaux_prise", "Groupe 5 panneaux Prise") is None   # couper la prise couperait les panneaux


def test_selecteurs():
    assert resoudre({"type": "chauffage"}, INV) == ["climate.chambre_apolline", "climate.maison_room_0_climatisation",
                                                     "climate.maison_room_3_climatisation", "switch.radiateur_ninon"]
    assert resoudre({"type": "chauffage", "sauf": ["climate.maison_room_3_climatisation"], "etage": "Étage"}, INV) == ["climate.chambre_apolline", "switch.radiateur_ninon"]
    assert resoudre({"type": "pac", "pieces": ["chambre"]}, INV) == ["climate.maison_room_0_climatisation"]
    assert resoudre({"seulement": ["cover.volet_sejour", "lock.serrure_entree"]}, INV) == ["cover.volet_sejour"]
    # un radiateur ajouté plus tard entre tout seul dans « tous les chauffages »
    assert "switch.nouveau" in resoudre({"type": "chauffage"}, {**INV, "switch.nouveau": {"type": "radiateur"}})


def test_plage_qui_passe_minuit_et_jours():
    b = {"de": "22:00", "a": "06:00"}
    assert plage(b, {}, datetime(2026, 12, 2, 23, 0, tzinfo=PARIS)) == (True, datetime(2026, 12, 2, 22, 0, tzinfo=PARIS))
    assert plage(b, {}, datetime(2026, 12, 3, 5, 0, tzinfo=PARIS))[0]
    assert plage(b, {}, datetime(2026, 12, 3, 12, 0, tzinfo=PARIS)) == (False, datetime(2026, 12, 3, 22, 0, tzinfo=PARIS))
    assert not plage({"de": "08:00", "a": "09:00", "jours": ["sam", "dim"]}, {}, datetime(2026, 12, 2, 8, 30, tzinfo=PARIS))[0]  # mercredi


def test_verification_des_fiches():
    assert verifier_fiche(PRECHAUFFAGE, INTERDITS) == []
    mauvaise = {**PRECHAUFFAGE, "id": "Mauvais id", "niveau": "garde-fous", "faire": [{"brique": "eteindre", "appareils": {"seulement": ["lock.serrure_entree"]}}],
                "quand": [{"brique": "magie"}]}
    r = verifier_fiche(mauvaise, INTERDITS)
    assert any("identifiant" in x for x in r) and any("niveau" in x for x in r) and any("interdit" in x for x in r) and any("inconnue" in x for x in r)


# ---------------------------------------------------------------- cycle du préchauffage
def etats(heure_pac=20.0, presents="home"):
    return {"climate.maison_room_0_climatisation": {"state": "heat", "attributes": {"temperature": heure_pac, "preset_mode": "prog", "min_temp": 16, "max_temp": 30}},
            "climate.maison_room_3_climatisation": {"state": "off", "attributes": {"temperature": None, "preset_mode": "none"}},
            "input_boolean.mode_location": {"state": "off"}}


def obs(demain="Rouge", rouge_actif=False, vide=False, **k):
    return {"etats": etats(**k), "tempo": "Blanc", "tempo_demain": demain, "heures_creuses": True, "jour_rouge_actif": rouge_actif,
            "delestage_en_cours": False, "presence": {"vide": vide, "depuis": None}, "modes": set(), "en_cours": set()}


def a(h, m=0, jour=2):
    return datetime(2026, 12, jour, h, m, tzinfo=PARIS)


def test_prechauffage_propose_la_veille_puis_agit_seul_la_nuit_et_remet_comme_avant():
    r, mem = FicheRoutine(PRECHAUFFAGE, DEFAUTS, INV), {}
    reg = {"mode": "Me proposer"}
    # 20 h la veille : demain rouge → proposition à l'avance, valable jusqu'à 2 h
    d = r.decider(obs(), mem, reg, a(20))
    p = next(x for x in d if x["type"] == "proposer")
    assert p["cle"] == "plan_2026-12-03" and p["etapes"] == [] and p["expire"].startswith("2026-12-03T02:00")
    r.executee(p, mem, a(20, 5))                             # Grégory accepte
    assert not [x for x in r.decider(obs(), mem, reg, a(23)) if x["type"] == "proposer"]
    # 2 h : agit seul (accord donné), photo puis consigne +1,5 °C sur la zone qui chauffe seulement
    d = r.decider(obs(), mem, reg, a(2, 0, 3))
    x = next(x for x in d if x.get("cle") == "debut")
    assert x["type"] == "agir" and x["etapes"] == [{"service": "climate.set_temperature", "entite": "climate.maison_room_0_climatisation", "donnees": {"temperature": 21.5}}]
    assert x["inverse"][-1] == {"service": "climate.set_preset_mode", "entite": "climate.maison_room_0_climatisation", "donnees": {"preset_mode": "prog"}}
    r.executee(x, mem, a(2, 0, 3))
    assert not r.decider(obs(heure_pac=21.5), mem, reg, a(4, 0, 3))   # pendant : rien de plus
    # 5 h 50 : fin, remise comme avant (programmation), toujours automatique
    d = r.decider(obs(heure_pac=21.5), mem, reg, a(5, 50, 3))
    f = next(x for x in d if x.get("cle") == "fin")
    assert f["type"] == "agir" and f["liberer"] == ["climate.maison_room_0_climatisation"]
    r.executee(f, mem, a(5, 50, 3))
    assert not mem["actif"] and "2026-12-03" in mem["finies"]


def test_prechauffage_ne_fait_rien_si_pas_rouge_maison_vide_location_ou_sans_accord():
    r = FicheRoutine(PRECHAUFFAGE, DEFAUTS, INV)
    assert not [x for x in r.decider(obs(demain="Bleu"), {}, {"mode": "Automatique"}, a(2, 0, 3)) if x["type"] == "agir"]
    assert not [x for x in r.decider(obs(vide=True), {}, {"mode": "Automatique"}, a(2, 0, 3)) if x["type"] == "agir"]
    o = obs(); o["etats"]["input_boolean.mode_location"]["state"] = "on"
    assert not [x for x in r.decider(o, {}, {"mode": "Automatique"}, a(2, 0, 3)) if x["type"] == "agir"]
    # Me proposer sans accord la veille : propose sur le moment (pas d'action seule)
    d = r.decider(obs(), {}, {"mode": "Me proposer"}, a(2, 0, 3))
    assert [x["type"] for x in d if x.get("cle") == "debut"] == ["proposer"]


def test_remise_en_etat_attend_la_fin_du_delestage_et_zone_prise_par_plus_prioritaire():
    r, reg = FicheRoutine(PRECHAUFFAGE, DEFAUTS, INV), {"mode": "Automatique"}
    mem = {"actif": True, "debut": a(2, 0, 3).isoformat(), "occ": "2026-12-03",
           "photo": {"climate.maison_room_0_climatisation": {"state": "heat", "preset_mode": "prog", "temperature": 20}}}
    d = r.decider(obs(rouge_actif=True), mem, reg, a(6, 5, 3))
    assert [x["type"] for x in d] == ["noter"] and mem["attente"]
    assert [x.get("cle") for x in r.decider(obs(), mem, reg, a(22, 1, 3)) if x["type"] == "agir"] == ["fin"]
    o = obs(); o["pris_par_plus_prioritaire"] = lambda e, p: True          # Présence pilote déjà la PAC
    assert not [x for x in r.decider(o, {}, reg, a(2, 0, 3)) if x["type"] == "agir"]


# ---------------------------------------------------------------- boucle complète
class FauxHA:
    def __init__(self, e):
        self.e, self.appels, self.publie = e, [], {}

    async def etats(self):
        return json.loads(json.dumps(self.e))

    async def appeler(self, service, donnees):
        self.appels.append((service, donnees))
        ent = donnees.get("entity_id")
        if service == "input_text.set_value":
            self.e[ent]["state"] = donnees["value"]
        elif service == "climate.set_temperature":
            self.e[ent]["attributes"]["temperature"] = donnees["temperature"]
        elif service.endswith((".turn_on", ".turn_off")) and ent in self.e:
            self.e[ent]["state"] = "on" if service.endswith("_on") else "off"
        elif service == "climate.set_hvac_mode":
            self.e[ent]["state"] = donnees["hvac_mode"]

    async def carnet(self, debut, fin):
        return []

    async def rendre(self, modele):
        return json.dumps([["climate.maison_room_0_climatisation", "PAC Chambre", "Chambre", None],
                           ["climate.thermostat_chambre", "Thermostat Chambre", "Chambre", None],
                           ["sensor.temperature_chambre_thermostat_moes", "T", "Chambre", None]])

    async def publier(self, entite, etat, attributs):
        self.publie[entite] = (etat, json.loads(json.dumps(attributs, default=str)))


def faux():
    e = {k: {"entity_id": k, **v} for k, v in etats().items()}
    e.update({k: {"entity_id": k, "state": v} for k, v in {"sensor.compteur_maison_puissance_totale": "300",
              "sensor.maison_rte_tempo_couleur_actuelle": "Blanc", "sensor.maison_rte_tempo_prochaine_couleur": "Rouge",
              "binary_sensor.maison_rte_tempo_heures_creuses": "on", "input_text.gm_pilote_decision": "",
              "input_text.delestage_en_cours": "", "input_boolean.delestage_jour_rouge_actif": "off",
              "sensor.temperature_chambre_thermostat_moes": "19.5"}.items()})
    return FauxHA(e)


async def test_boucle_fiche_installee_reglee_et_executee(tmp_path):
    ha = faux()
    p = Pilote(ha, {}, tmp_path)
    assert (tmp_path / "routines" / "prechauffage_rouge.json").exists()
    await p.cycle(a(20))
    att = ha.publie["sensor.gm_pilote"][1]
    fiche = att["routines"]["prechauffage_rouge"]
    assert fiche["fiche"] and fiche["appareils"] == ["climate.maison_room_0_climatisation"] and fiche["mode"] == "Me proposer"
    assert [x["routine"] for x in att["propositions"]] == ["prechauffage_rouge"]
    # Grégory règle la hausse à 2 °C et passe la fiche en Automatique depuis GM Home
    for dec in ("regler:prechauffage_rouge:ecart:2", "regler:prechauffage_rouge:ecart:9", "mode:prechauffage_rouge:Automatique"):
        ha.e["input_text.gm_pilote_decision"]["state"] = dec
        await p.cycle(a(20, 1), avec_routines=False)
    f = json.loads((tmp_path / "routines" / "prechauffage_rouge.json").read_text())
    assert f["reglages"]["ecart"]["valeur"] == 2 and f["mode"] == "Automatique"   # 9 °C refusé (hors limites)
    await p.cycle(a(2, 0, 3))
    assert ha.e["climate.maison_room_0_climatisation"]["attributes"]["temperature"] == 22
    assert ha.publie["sensor.gm_pilote"][1]["pilotes"] == {"climate.maison_room_0_climatisation": "prechauffage_rouge"}
    assert p.temperatures() == {"Chambre": 19.5}                     # sonde de pièce trouvée par l'inventaire


async def test_fiche_refusee_au_chargement(tmp_path):
    (tmp_path / "routines").mkdir()
    (tmp_path / "routines" / "pirate.json").write_text(json.dumps({**PRECHAUFFAGE, "id": "pirate",
        "faire": [{"brique": "eteindre", "appareils": {"seulement": ["lock.serrure_entree"]}}]}))
    p = Pilote(faux(), {}, tmp_path)
    assert "pirate" in p.fiches_refusees and not p._routine("pirate")


def test_textes_en_francais():
    r = FicheRoutine(PRECHAUFFAGE, DEFAUTS, INV)
    assert r.description() == "consigne +1,5 °C (2 appareils)"
    p = next(x for x in r.decider(obs(), {}, {"mode": "Me proposer"}, a(20)) if x["type"] == "proposer")
    assert p["texte"].endswith("de 2 h à 5 h 50 — d'accord ?")


# ---------------------------------------------------------------- Jour rouge (reprise de l'automatisation du 29/11)
from fiches import JOUR_ROUGE  # noqa: E402

INV_ROUGE = {**INV, "switch.chauffage_sonoff_1000a9271b": {"nom": "PAC piscine", "piece": "Piscine", "etage": None, "type": "piscine"}}


def etats_rouge(pac="heat", apolline="heat", ninon="on", piscine="on"):
    return {"climate.maison_room_0_climatisation": {"state": pac, "attributes": {"temperature": 20, "preset_mode": "prog"}},
            "climate.maison_room_3_climatisation": {"state": "off", "attributes": {"temperature": None, "preset_mode": "none"}},
            "climate.chambre_apolline": {"state": apolline, "attributes": {"temperature": 19, "preset_mode": None}},
            "switch.radiateur_ninon": {"state": ninon}, "switch.chauffage_sonoff_1000a9271b": {"state": piscine},
            "input_boolean.mode_location": {"state": "off"}}


def obs_rouge(tempo="Rouge", hc=False, temperatures=None, **k):
    return {"etats": etats_rouge(**k), "tempo": tempo, "tempo_demain": "Blanc", "heures_creuses": hc, "jour_rouge_actif": False,
            "delestage_en_cours": False, "presence": {"vide": False}, "modes": set(), "en_cours": set(), "temperatures": temperatures or {}}


def test_jour_rouge_coupe_a_6_h_garde_fou_puis_remet_a_22_h():
    r, mem, reg = FicheRoutine({**JOUR_ROUGE, "mode": "Automatique"}, DEFAUTS, INV_ROUGE), {}, {"mode": "Automatique"}
    assert verifier_fiche(JOUR_ROUGE, INTERDITS) == [] and JOUR_ROUGE["mode"] == "Désactivé"   # installée désactivée
    assert not [x for x in r.decider(obs_rouge(hc=True), mem, reg, a(5, 59, 3)) if x["type"] == "agir"]   # encore en heures creuses
    d = r.decider(obs_rouge(), mem, reg, a(6, 0, 3))
    x = next(x for x in d if x.get("cle") == "debut")
    services = {(e["service"], e["entite"]) for e in x["etapes"]}
    assert services == {("climate.set_hvac_mode", "climate.maison_room_0_climatisation"), ("climate.set_hvac_mode", "climate.chambre_apolline"),
                        ("switch.turn_off", "switch.radiateur_ninon"), ("switch.turn_off", "switch.chauffage_sonoff_1000a9271b")}
    assert "switch.chauffe_eau_interrupteur_1" not in str(x)          # le chauffe-eau n'est plus touché (cause du souci de 22 h)
    r.executee(x, mem, a(6, 0, 3))
    # garde-fou : la chambre descend à 14,5 °C → en heures pleines rouges, RIEN n'est rallumé (Grégory, 08/12/2026) :
    # seulement un rappel (alerte Hector), une fois par pièce et par jour
    froid = lambda: obs_rouge(pac="off", apolline="off", ninon="off", piscine="off", temperatures={"Chambre": 14.5, "Chambre Apolline": 17})  # noqa: E731
    d = r.decider(froid(), mem, reg, a(9, 0, 3))
    assert not [x for x in d if x["type"] in ("agir", "proposer")]
    assert [x["texte"] for x in d if x["type"] == "rappeler"] == ["Chambre à 14,5 °C, sous le minimum de 15 °C : rien rallumé (heures pleines rouges)"]
    assert not [x for x in r.decider(froid(), mem, reg, a(9, 30, 3)) if x["type"] in ("agir", "rappeler")]
    # une zone remise en chauffe par l'ancien garde-fou (avant 0.14.2) repart vers l'arrêt, après la dérogation d'un geste
    mem["cibles"]["climate.maison_room_0_climatisation"] = {"hvac": "heat", "temp": 16}
    o = froid(); o["etats"]["climate.maison_room_0_climatisation"]["state"] = "heat"
    d = r.decider(o, mem, reg, a(9, 40, 3))
    assert mem["cibles"]["climate.maison_room_0_climatisation"]["hvac"] == "off"
    assert not [x for x in d if x["type"] == "agir" and any(e.get("donnees", {}).get("hvac_mode") == "heat" for e in x["etapes"])]
    # 22 h (heures creuses) : tout est remis comme le matin, chaque appareil à son état d'avant
    d = r.decider(obs_rouge(hc=True, pac="off", apolline="off", ninon="off", piscine="off"), mem, reg, a(22, 0, 3))
    f = next(x for x in d if x.get("cle") == "fin")
    assert {"service": "switch.turn_on", "entite": "switch.radiateur_ninon"} in f["etapes"]
    assert {"service": "climate.set_preset_mode", "entite": "climate.maison_room_0_climatisation", "donnees": {"preset_mode": "prog"}} in f["etapes"]


def test_jour_rouge_rien_un_jour_blanc_mais_l_emporte_sur_la_location():
    r, reg = FicheRoutine({**JOUR_ROUGE, "mode": "Automatique"}, DEFAUTS, INV_ROUGE), {"mode": "Automatique"}
    assert not [x for x in r.decider(obs_rouge(tempo="Blanc"), {}, reg, a(9, 0, 3)) if x["type"] == "agir"]
    o = obs_rouge(); o["etats"]["input_boolean.mode_location"]["state"] = "on"
    assert [x for x in r.decider(o, {}, reg, a(9, 0, 3)) if x["type"] == "agir"]   # pas de location les jours rouges


async def test_bascule_indicateur_couleur_du_jour_et_chocs(tmp_path):
    ha = faux()
    ha.e.update({k: {"entity_id": k, **v} for k, v in etats_rouge().items()})
    ha.e["input_boolean.delestage_jour_rouge_actif"] = {"entity_id": "input_boolean.delestage_jour_rouge_actif", "state": "off"}
    ha.e["binary_sensor.maison_rte_tempo_heures_creuses"]["state"] = "off"
    # 6 h 01 : le capteur « couleur actuelle » dit encore Blanc, mais le changement de jour est passé → Rouge
    ha.e["sensor.maison_rte_tempo_couleur_actuelle"]["state"] = "Blanc"
    ha.e["sensor.maison_rte_tempo_prochaine_couleur_changement"] = {"entity_id": "x", "state": a(6, 0, 3).isoformat()}
    p = Pilote(ha, {}, tmp_path)
    p.inventaire.update(INV_ROUGE); p.inventaire_le = a(6, 0, 3)
    assert (tmp_path / "routines" / "jour_rouge.json").exists()
    await p.cycle(a(6, 1, 3))
    assert ha.e["switch.radiateur_ninon"]["state"] == "on"                    # fiche désactivée : l'automatisation pilote encore
    assert any("jour_rouge" in c["routines"] for c in ha.publie["sensor.gm_pilote"][1]["chocs"])
    ha.e["input_text.gm_pilote_decision"]["state"] = "mode:jour_rouge:Automatique"   # la bascule
    await p.cycle(a(6, 2, 3), avec_routines=False)
    await p.cycle(a(6, 3, 3))
    assert ha.e["input_boolean.delestage_jour_rouge_actif"]["state"] == "on"   # indicateur lu par les autres routines et GM Home
    assert ("switch.turn_off", {"entity_id": "switch.radiateur_ninon"}) in ha.appels
    att = ha.publie["sensor.gm_pilote"][1]
    paires = [tuple(sorted(c["routines"])) for c in att["chocs"] if "jour_rouge" in c["routines"]]
    assert "jour_rouge" in att["modes"] and len(paires) == len(set(paires))   # plus de doublon fiche + automatisation
    assert all(c["gagnant"] == "jour_rouge" for c in att["chocs"] if set(c["routines"]) == {"presence", "jour_rouge"})


def test_jour_rouge_recoupe_ce_que_rallume_une_automatisation_mais_pas_un_geste_ni_une_zone_suivie():
    """Jour rouge l'emporte (Grégory, 30/11/2026) : Puissance maximale remet à 6 h 05 un radiateur qu'elle avait coupé avant 6 h."""
    r, mem, reg = FicheRoutine({**JOUR_ROUGE, "mode": "Automatique"}, DEFAUTS, INV_ROUGE), {}, {"mode": "Automatique"}
    # 6 h : le radiateur de Ninon est déjà coupé (par Puissance maximale) → pas dans la photo
    d = r.decider(obs_rouge(ninon="off"), mem, reg, a(6, 0, 3))
    r.executee(next(x for x in d if x.get("cle") == "debut"), mem, a(6, 0, 3))
    assert "switch.radiateur_ninon" not in mem["photo"]
    eteint = dict(pac="off", apolline="off", piscine="off")

    def rallume(user=None, **k):
        o = obs_rouge(ninon="on", **{**eteint, **k})
        o["etats"]["switch.radiateur_ninon"]["context"] = {"id": "x", "user_id": user, "parent_id": "y"}
        return o
    # 6 h 05 : rallumé par une automatisation (aucun utilisateur derrière) → recoupé aussitôt, et remis à la fin
    x = next(x for x in r.decider(rallume(), mem, reg, a(6, 5, 3)) if x.get("cle") == "recoupe")
    assert x["type"] == "agir" and x["etapes"] == [{"service": "switch.turn_off", "entite": "switch.radiateur_ninon"}]
    r.executee(x, mem, a(6, 5, 3))
    assert mem["photo"]["switch.radiateur_ninon"]["state"] == "on"
    # délai de grâce (les clouds mettent jusqu'à une minute à suivre) : pas de second ordre tout de suite
    assert not [x for x in r.decider(rallume(), mem, reg, a(6, 6, 3)) if x.get("cle") == "recoupe"]
    assert [x for x in r.decider(rallume(), mem, reg, a(6, 9, 3)) if x.get("cle") == "recoupe"]
    # geste de Grégory (depuis GM Home ou Hector) : respecté
    assert not [x for x in r.decider(rallume(user="gregory"), mem, reg, a(7, 0, 3)) if x.get("cle") == "recoupe"]
    # zone de la PAC suivie par sa consigne (arrêt) : laissée au maintien de la PAC (durée de dérogation), pas recoupée ici
    assert not [x for x in r.decider(rallume(user="gregory", pac="heat"), mem, reg, a(7, 1, 3)) if x.get("cle") == "recoupe"]
    o = rallume(pac="heat"); o["etats"]["switch.radiateur_ninon"]["state"] = "off"
    assert not [x for x in r.decider(o, mem, reg, a(7, 2, 3)) if x.get("cle") == "recoupe"]
    # 22 h : tout remis, radiateur de Ninon compris
    f = next(x for x in r.decider(obs_rouge(hc=True, ninon="off", **eteint), mem, reg, a(22, 0, 3)) if x.get("cle") == "fin")
    assert {"service": "switch.turn_on", "entite": "switch.radiateur_ninon"} in f["etapes"]


def test_mesure_et_rappel_depense_du_jour():
    f = {"id": "alerte_depense", "nom": "Alerte dépense électricité", "icone": "💶", "niveau": "optimisation", "mode": "Automatique",
         "reglages": {"seuil": {"nom": "Seuil dépense", "valeur": 9, "unite": "€", "min": 1, "max": 50, "pas": 0.5}},
         "quand": [{"brique": "mesure", "capteur": "sensor.depense_electricite_du_jour", "au_dessus": "{seuil}"}],
         "faire": [{"brique": "rappeler", "message": "La dépense d'électricité du jour dépasse le seuil"}], "a_la_fin": "rien"}
    assert verifier_fiche(f, INTERDITS) == []
    assert verifier_fiche({**f, "quand": [{"brique": "mesure", "capteur": "lock.x", "au_dessus": 3}]}, INTERDITS)
    r, mem = FicheRoutine(f, DEFAUTS, INV), {}
    o = obs(); o["etats"]["sensor.depense_electricite_du_jour"] = {"state": "8.40"}
    assert not [x for x in r.decider(o, mem, {"mode": "Automatique"}, a(18)) if x["type"] != "retirer"]   # 8,40 € : rien
    o["etats"]["sensor.depense_electricite_du_jour"] = {"state": "9.12"}
    d = r.decider(o, mem, {"mode": "Automatique"}, a(19))
    assert [x["type"] for x in d] == ["rappeler"] and "dépasse" in d[0]["texte"]
    assert not [x for x in r.decider(o, mem, {"mode": "Automatique"}, a(20)) if x["type"] == "rappeler"]   # une fois par jour
    assert resoudre({}, INV) == [] and resoudre(None, INV) == []                                              # jamais « tous »


def test_brique_surplus_jamais_un_jour_rouge():
    """Grégory (04/12/2026) : un jour rouge, même avec du soleil, on ne joue pas au surplus."""
    r = FicheRoutine(PRECHAUFFAGE, DEFAUTS, INV)
    b = {"brique": "surplus", "minimum_w": 500}
    for tempo, attendu in (("Bleu", True), ("Rouge", False)):
        o = {"etats": {DEFAUTS["puissance_reseau"]: {"state": "-2000"}}, "tempo": tempo}
        assert r._brique(b, o, {}, {}, a(12), 0) is attendu
