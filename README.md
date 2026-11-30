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

## GM Pilote (`gm_pilote`) — lot 5 de GM Home
Agents de pilotage, dans Home Assistant (24 h / 24 sur le Toshiba). Calculs déterministes (`strategies.py`), boucle et
garde-fous communs (`pilote.py`). Aucune exposition réseau : l'extension parle seulement à Home Assistant (jeton du Supervisor).

- **Stratégies** : chacune a un mode `Automatique` / `Me proposer` / `Désactivé` (un `input_select` dans Home Assistant,
  réglé depuis l'engrenage de GM Home ; absent = Désactivé). En Automatique, la stratégie réglée par Grégory vaut
  validation (règle commune 4) ; en Me proposer, une proposition valable 15 min apparaît dans GM Home (et en
  notification Home Assistant).
- **Chauffe-eau** (0.1.0) : marche sur le surplus solaire (export confirmé 3 min, assez pour couvrir la chauffe à
  « import accepté » près), arrêt automatique quand l'import dépasse ce seuil 3 min (après 10 min de marche ; tout de
  suite un jour rouge) ou quand le ballon est chaud ; le programme Tuya 22 h → 6 h reste le filet de sécurité, et
  l'agent le remet en marche s'il est arrêté 15 min après le début des heures creuses (jamais sans eau chaude).
  Garde-fous : démarrages par jour, 10 min d'arrêt minimal, rien pendant un délestage.
  Réglages : `input_select.strategie_chauffe_eau`, `input_number.chauffe_eau_import_accepte` (W),
  `input_number.chauffe_eau_demarrages_max_par_jour`.
- **Décisions de Grégory** : GM Home écrit `accepter:<id>`, `refuser:<id>` ou `annuler:<id>` dans
  `input_text.gm_pilote_decision` ; l'agent l'applique et le vide. Refus ou annulation : la stratégie se retire 1 h.
- **État publié** : `sensor.gm_pilote` (attributs `strategies`, `propositions`, `journal` des 30 dernières lignes).
  Journal complet : `/data/journal.jsonl` de l'extension, et carnet de bord de Home Assistant.
- **Garde-fous communs** : services `switch.turn_on/off` seulement, une entité par action ; jamais la serrure,
  l'alarme ni les thermostats Moes de secours (`climate.thermostat_*`).
- Tests : `python3 -m pytest tests/test_pilote.py`.
