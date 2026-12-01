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

## Mode secours (1.2.0)
Si Home Assistant ne répond plus (arrêté, bloqué au démarrage), l'agent accepte encore un jeton déjà validé dans les
30 derniers jours (seule son empreinte SHA-256 est gardée dans `/data`), uniquement pour les gestes de secours :
état et journaux (`core`, `host`, `supervisor`, `network`, `dns`, `resolution`), `core/start|restart|stop`,
`host/reboot`, `dns/restart`. Tout le reste répond 503. Un jeton refusé par Home Assistant est oublié.
