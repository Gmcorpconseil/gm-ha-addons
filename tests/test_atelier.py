"""Tests de l'atelier (python3 -m pytest tests/) : demandes verifier / enregistrer / supprimer, essai à blanc."""
import json, os, sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gm_pilote"))
import atelier  # noqa: E402
from fiches import PRECHAUFFAGE  # noqa: E402
from pilote import DEFAUTS, Pilote  # noqa: E402
from test_fiches import INV, a, faux  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
VOLETS = {"id": "volets_soir", "nom": "Volets fermés le soir", "icone": "🌙", "niveau": "optimisation", "mode": "Automatique",
          "quand": [{"brique": "horaire", "de": "18:00", "a": "23:00"}], "seulement_si": [],
          "faire": [{"brique": "volet", "action": "fermer", "appareils": {"type": "volet"}}], "a_la_fin": "rien"}


def test_essai_a_blanc_compte_les_periodes():
    debut, fin = a(0, 0, 1), a(0, 0, 4)          # 3 jours
    hist = {DEFAUTS["couleur_tempo"]: [(debut, "Bleu")]}
    r = atelier.essai_a_blanc(VOLETS, DEFAUTS, INV, hist, debut, fin)
    assert r["fois"] == 3 and r["heures"] == 15.0 and r["exemples"][-1]["debut"].startswith("2026-12-03T18:00")
    # préchauffage : demain rouge annoncé le 2 au soir seulement → une nuit (2 h → 5 h 50 le 3)
    hist = {DEFAUTS["couleur_tempo_demain"]: [(debut, "Blanc"), (a(11, 0, 2), "Rouge"), (a(6, 0, 3), "Blanc")],
            DEFAUTS["couleur_tempo"]: [(debut, "Blanc")]}
    r = atelier.essai_a_blanc(PRECHAUFFAGE, DEFAUTS, INV, hist, debut, fin)
    assert r["fois"] == 1 and r["exemples"][0]["debut"].startswith("2026-12-03T02:00") and r["exemples"][0]["fin"].startswith("2026-12-03T05:50")


async def test_verifier_enregistrer_supprimer(tmp_path):
    ha = faux()
    async def historique(ents, debut, fin):
        return {DEFAUTS["couleur_tempo"]: [(debut, "Bleu")]}
    ha.historique = historique
    p = Pilote(ha, {}, tmp_path)
    p.inventaire.update(INV); p.inventaire_le = a(12)
    p.etats = await ha.etats()
    # vérifier : rien d'enregistré, appareils réels, essai à blanc
    p.recevoir_demande({"action": "verifier", "demande": "d_1", "fiche": json.dumps(VOLETS)})
    await p.traiter_demandes(a(12))
    r = p.mem["demandes"][-1]
    assert r["ok"] and [x["entite"] for x in r["appareils"]] == ["cover.volet_sejour"] and r["essai"]["fois"] >= 6
    assert not (tmp_path / "routines" / "volets_soir.json").exists()
    # enregistrer : nouvelle fiche → « Me proposer » même si l'IA a écrit Automatique
    p.recevoir_demande({"action": "enregistrer", "demande": "d_2", "fiche": VOLETS})
    await p.traiter_demandes(a(12, 1))
    f = json.loads((tmp_path / "routines" / "volets_soir.json").read_text())
    assert p.mem["demandes"][-1]["enregistree"] and f["mode"] == "Me proposer" and p._routine("volets_soir")
    # une fiche qui vise la serrure ou reprend l'identifiant d'une routine intégrée est refusée
    for mauvaise in ({**VOLETS, "id": "pirate", "faire": [{"brique": "eteindre", "appareils": {"seulement": ["lock.serrure_entree"]}}]},
                     {**VOLETS, "id": "presence"}):
        p.recevoir_demande({"action": "enregistrer", "demande": "d_3", "fiche": json.dumps(mauvaise)})
        await p.traiter_demandes(a(12, 2))
        assert not p.mem["demandes"][-1]["ok"]
    assert not (tmp_path / "routines" / "pirate.json").exists()
    # supprimer : refusé si en cours, accepté sinon
    p._mem(p._routine("volets_soir"))["actif"] = True
    p.recevoir_demande({"action": "supprimer", "demande": "d_4", "fiche": "volets_soir"})
    await p.traiter_demandes(a(12, 3))
    assert not p.mem["demandes"][-1]["ok"]
    p._mem(p._routine("volets_soir"))["actif"] = False
    p.recevoir_demande({"action": "supprimer", "demande": "d_5", "fiche": "volets_soir"})
    await p.traiter_demandes(a(12, 4))
    assert p.mem["demandes"][-1]["ok"] and not (tmp_path / "routines" / "volets_soir.json").exists() and not p._routine("volets_soir")
    assert len(p.mem["demandes"]) == 5
    await p.publier(a(12, 5))
    att = ha.publie["sensor.gm_pilote"][1]
    assert att["demandes"][-1]["demande"] == "d_5" and "cover.volet_sejour" in att["inventaire"]
