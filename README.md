# GM Home – extensions Home Assistant

Dépôt **public** d'extensions Home Assistant pour GM Home (Grégory). Il ne contient **que du code, aucun secret**.
Le projet GM Home lui-même est dans le dépôt privé `Gmcorpconseil/gm-home`.

## GM Agent (`gm_agent`)
Donne à GM Home, à Hector et à Claude un accès contrôlé à ce que l'API REST de Home Assistant ne permet pas :

| Route | Rôle |
|---|---|
| `GET /sante` | Vérifie que l'agent répond |
| `POST /ws` | Une commande WebSocket de Home Assistant (pièces, registre des entités, tableau Énergie…), corps JSON `{"type": "…", …}`, sous l'identité de l'appelant (en-tête `X-GM-Agent-As: supervisor` pour l'identité technique) |
| `* /supervisor/<chemin>` | API du Supervisor (extensions, sauvegardes, réseau, journaux) |
| `* /core/<chemin>` | API REST de Home Assistant |

**Sécurité** : chaque appel porte `Authorization: Bearer <jeton>`, un jeton longue durée d'un **administrateur**
de Home Assistant, vérifié auprès de Home Assistant (5 min de cache). Supprimer ce jeton dans Home Assistant
(profil → Sécurité) coupe l'accès. Chaque appel est noté dans le journal de l'extension (sans les jetons).
L'agent n'est exposé que sur le port 8099 du réseau local et par le tunnel Cloudflare.

### Installation (une fois)
1. Home Assistant → boutique d'extensions → ⋮ → Dépôts → ajouter `https://github.com/Gmcorpconseil/gm-ha-addons`.
2. Installer **GM Agent**, activer « Lancer au démarrage » et « Chien de garde », démarrer.
3. Extension **Cloudflared** → Configuration → Hôtes supplémentaires → hôte `agent.gm-partner.com`,
   service `http://172.30.32.1:8099` → Enregistrer → redémarrer Cloudflared.
4. Jeton administrateur rangé dans les secrets réseau de l'environnement de travail de Claude
   (hôte `agent.gm-partner.com`, en-tête Authorization, préfixe Bearer) — jamais dans un dépôt ni une conversation.

### Tests
`pip install aiohttp pytest pytest-aiohttp` puis `python3 -m pytest tests/` (faux Supervisor et faux Home Assistant).

## GM Pilote (`gm_pilote`) — moteur de routines de GM Home (lot 5)
Dans Home Assistant (24 h / 24 sur le Toshiba). Calculs déterministes (`routines.py`), boucle, arbitrage et garde-fous
communs (`pilote.py`). Aucune exposition réseau : l'extension parle seulement à Home Assistant (jeton du Supervisor).

- **Routine** = fiche : nom, priorité, appareils qu'elle peut toucher, mode `Automatique` / `Me proposer` / `Désactivé`
  (`input_select.strategie_<routine>`, absent = Désactivé) et réglages rangés dans Home Assistant (modifiables depuis
  l'engrenage de GM Home). En Automatique, la routine réglée par Grégory vaut validation (règle commune 4) ; en
  Me proposer, une proposition valable 15 min apparaît dans GM Home (et en notification Home Assistant).
- **Un seul pilote par appareil** : priorités garde-fous > délestage > location > présence > optimisation ; une routine
  moins prioritaire ne prend pas un appareil déjà piloté (`pilotes` publié). **Chocs possibles** entre routines (y compris
  les délestages qui tournent en automatisations) calculés et publiés (`chocs`). Dans un même niveau (0.11.0, Grégory,
  30/11/2026) : **Jour rouge l'emporte sur Puissance maximale** (`ORDRE_DANS_NIVEAU`).
- **Délestage tenu** (0.11.0) : pendant sa situation, une routine de niveau délestage (Jour rouge) recoupe un de ses
  appareils rallumé par une automatisation ou une programmation (ex. Puissance maximale qui remet ce qu'elle avait coupé
  avant 6 h) ; jamais contre un geste de Grégory (état changé par un utilisateur) ni contre son garde-fou ; l'appareil
  recoupé est remis à la fin.
- **Présence et absence** (0.2.0) : présence = un des téléphones cochés dans GM Home (`input_text.telephones_presence`,
  suiveurs Wi-Fi de la Freebox). Maison vide depuis `input_number.absence_delai_minutes` (30) → photo des zones de la PAC
  qui chauffent, consigne `input_number.temperature_absence_courte` (16 °C, minimum de la PAC) ; au-delà de
  `input_number.absence_longue_heures` (12) → mode Absence de la PAC (hors-gel). Retour → tout remis comme avant
  (toujours automatique ; un jour rouge en cours, après la fin du délestage). Rien en mode Location
  (`input_boolean.mode_location`) ni si un téléphone est inconnu. Mode : `input_select.strategie_presence`.
- **Chauffe-eau au soleil** (0.1.0) : marche sur le surplus solaire (export confirmé 3 min), arrêt automatique sur import
  ou ballon chaud. **Heures creuses** (0.11.0, option b de Grégory du 30/11/2026, remplace le programme Tuya 22 h → 6 h, à
  supprimer ensuite dans l'appli du fabricant) : mis en marche au début des heures creuses une fois par nuit, toujours
  automatique, jamais pendant un délestage (attend sa fin), arrêté à la fin des heures creuses s'il a été allumé par la
  routine ; déjà en marche (programme encore là) : rien. Réglages : `input_select.strategie_chauffe_eau`,
  `input_number.chauffe_eau_marge_economique` (25 %, seuil économique depuis 0.14.0 : marche si le surplus atteint
  P × (1 − (1 − marge) × HC / HP), arrêt si import > P × HC / HP ; jamais un jour rouge ; tarifs dans l'option `tarifs_tempo`),
  `input_number.chauffe_eau_demarrages_max_par_jour`.
- **Décisions de Grégory** : GM Home écrit `accepter:<id>`, `refuser:<id>` ou `annuler:<id>` dans
  `input_text.gm_pilote_decision` ; l'agent l'applique et le vide. Refus ou annulation : la routine se retire 1 h.
  Depuis 0.15.0 (Telegram, 11/12/2026), on peut revenir sur une décision pendant **24 h** : `accepter:<id>` d'une
  proposition expirée ou refusée la fait quand même ; `refaire:<id>` refait une action annulée (id de l'action ou de la
  ligne « Annulé »). Garde-fous et priorités sont revérifiés à chaque fois. Chaque ligne du journal porte un `fil` (même
  valeur pour une proposition, son action, son annulation et sa reprise).
- **État publié** : `sensor.gm_pilote` (`routines`, `propositions`, `passees` (expirées ou refusées, 24 h), `journal` des
  30 dernières lignes avec `fil`, `action`, `annule`, `refait`, `pilotes`, `chocs`).
  Journal complet : `/data/journal.jsonl`, et carnet de bord de Home Assistant.
- **Garde-fous communs** : services `switch.turn_on/off`, `climate.set_temperature/set_hvac_mode/set_preset_mode`, une
  entité par étape, parmi les appareils déclarés par la routine ; jamais la serrure, l'alarme ni les thermostats Moes
  (`climate.thermostat_*`).
- Tests : `python3 -m pytest tests/` (avec `pytest-asyncio` et `pytest-aiohttp`).
## Mode secours (1.2.0)
Si Home Assistant ne répond plus (arrêté, bloqué au démarrage), l'agent accepte encore un jeton déjà validé dans les
30 derniers jours (seule son empreinte SHA-256 est gardée dans `/data`), uniquement pour les gestes de secours :
état et journaux (`core`, `host`, `supervisor`, `network`, `dns`, `resolution`), `core/start|restart|stop`,
`host/reboot`, `dns/restart`. Tout le reste répond 503. Un jeton refusé par Home Assistant est oublié.
