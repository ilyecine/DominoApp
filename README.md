# Serveur de domino en ligne

Python 3.10 ou plus récent. **Aucune installation de bibliothèque** : tout est dans la bibliothèque standard.

## Lancer le serveur sur ton PC (pour tester)

1. Installe Python depuis https://www.python.org/downloads/ (coche « Add python to PATH »).
2. Double-clique sur `lancer_serveur.bat` (ou, dans un terminal ouvert dans ce dossier :  `python server.py`)
3. Windows demande d'autoriser le réseau : accepte (réseaux privés).
4. Cherche l'adresse IP de ton PC : terminal, `ipconfig`, ligne « Adresse IPv4 » (par exemple 192.168.1.23).
5. Dans l'appli : **Jouer en ligne**, champ « Adresse du serveur » : `ws://192.168.1.23:8765`.

Pour jouer à plusieurs, chaque appareil (téléphone, BlueStacks) doit être sur le même Wi-Fi que le PC.
Sans autre joueur, tu peux tester seul : crée une table et démarre, des robots prennent les places libres.

Vérification : ouvre http://localhost:8765/health dans un navigateur : tu dois voir « ok ».

## Ce que fait le serveur

- **Arbitre unique** : il distribue les pierres, vérifie chaque coup et ne révèle jamais les mains.
  L'appli ne fait que s'afficher et envoyer « je joue cette pierre de ce côté ».
- **Tables** avec un code de 5 caractères, salon d'attente, choix de place, niveau des robots.
- **Robots** sur les places vides et pour les joueurs déconnectés ou absents (mêmes règles de jeu et même
  intelligence que le mode solo).
- **Reconnexion** : un joueur coupé a 30 s avant qu'un robot joue à sa place, et retrouve sa main en revenant.
- **Temps de réflexion** : 45 s par coup, puis un robot joue à sa place (15 s après deux coups automatiques).
- **Manches** : règles identiques au solo (jeu bloqué joueur par joueur, manche rejouée en cas d'égalité).
- **Fonds de table** : chaque code donne 1 déblocage par tranche de 30 jours (au moins 1). Le serveur retient les crédits
  et les fonds débloqués de chaque compte ; un fond ne se débloque que pendant un Premium actif. La base d'une version
  précédente est mise à niveau automatiquement au lancement. Offrir des déblocages : `python admin.py credits Karim --count 3`.
- **Protections** : limite de messages, taille maximale, jeton secret par joueur, coups invalides refusés.

## Tests

`python tests.py` : 19 tests (règles sur 3 000 manches, parties à 4 joueurs, robots, reconnexion, temps écoulé,
messages invalides, manche rejouée, 20 tables en parallèle, codes Premium, comptes, récupération, base sans
données en clair, outil d'administration, limites par IP...). Tous doivent passer.

## Comptes et Premium (étape 2)

- **Comptes** : chaque joueur reçoit automatiquement un compte anonyme (identifiant + jeton secret conservé sur
  son téléphone). Les comptes, le Premium et les codes sont dans `domino.db` : ils survivent aux redémarrages.
- **Clé de récupération** : le joueur peut en générer une (16 caractères) dans l'appli pour retrouver son compte
  et son Premium sur un autre téléphone. La restauration révoque l'ancien appareil. Elle peut être régénérée
  (l'ancienne cesse alors de fonctionner).
- **Codes Premium** : 12 caractères `XXXX-XXXX-XXXX` (11 au hasard + 1 caractère de contrôle qui détecte les fautes
  de frappe), à usage unique, durée choisie à la création (30 jours par défaut). Un code activé alors que le
  Premium est déjà en cours **prolonge** la durée. Un code non utilisé expire au bout d'un an (réglable).
- **Protections** : 5 essais ratés par joueur et par heure (30 par adresse IP), puis blocage. Les fautes de frappe
  détectées par le caractère de contrôle ne comptent pas comme des essais.
- **Confidentialité** : la base ne contient jamais un code, une clé de récupération ou un jeton en clair
  (empreintes HMAC avec `secret.key`). Les codes générés ne sont lisibles qu'au moment de la génération.

## Générer et gérer les codes

Double-clique sur `lancer_admin.bat` (ou `python admin.py`) : menu en français pour
générer des codes (avec export CSV pour Excel), vérifier un code, révoquer un code non utilisé,
voir les statistiques par lot, chercher un joueur, offrir des jours de Premium.
Commandes directes : `python admin.py gen --count 50 --days 30 --batch "facebook-decembre" --out codes.csv`.
L'outil peut tourner pendant que le serveur fonctionne. Donne un nom de lot à chaque génération (revendeur,
campagne...) : les statistiques te diront quels lots se vendent.

## Sauvegardes (important)

Sauvegarde régulièrement **`domino.db` ET `secret.key`** ensemble. Sans `secret.key`, les codes déjà générés et
les clés de récupération deviennent inutilisables. Ne les partage avec personne.

## Hébergement public

- Mettre le serveur derrière HTTPS (`wss://`) avec un proxy (Caddy ou nginx), puis lancer
  `python server.py --trust-proxy` pour que les limites d'essais comptent chaque joueur séparément.
  N'active `--trust-proxy` que si le serveur n'est joignable que par le proxy.
- Retirer `usesCleartextTraffic` du manifeste Android et mettre l'adresse `wss://...` par défaut dans l'appli.

## Limites actuelles

- Les tables en cours disparaissent si le serveur redémarre (les comptes et le Premium, eux, sont conservés).
- Un compte = un appareil à la fois : en se connectant ailleurs, l'ancien appareil est déconnecté.
- Pas de file d'attente publique (joueurs inconnus) : prévu plus tard, elle se branchera sur les tables existantes.

## Fichiers

`engine.py` règles (miroir de `Rules.kt`) · `bots.py` robots (miroir de `Bots.kt`) · `ws.py` WebSocket ·
`table.py` une table · `server.py` point d'entrée · `db.py` base SQLite · `codes.py` codes et clés ·
`admin.py` administration · `tests.py` tests · `lancer_serveur.bat` / `lancer_admin.bat` lanceurs Windows
