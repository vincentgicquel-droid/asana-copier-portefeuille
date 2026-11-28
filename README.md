# asana-copier-portefeuille

Copier un portefeuille (portfolio) Asana d'un workspace vers un autre, par
defaut de la **sandbox** vers la **production**.

Le script lit le portefeuille source, puis reproduit son equivalent dans le
workspace cible :

- **Portefeuille** : cree avec le meme nom (ou `--nom`) et la meme couleur ;
  s'il existe deja dans le workspace cible (meme nom), il est reutilise
  (idempotence, aucune double creation).
- **Champs personnalises** : ceux rattaches au portefeuille source sont
  retrouves par nom dans le workspace cible (accents, casse, emojis
  toleres) puis rattaches au portefeuille cible ; crees s'ils manquent
  (texte, nombre, enum et multi-enum avec leurs options). Les champs de
  type **Personnes** ne sont pas creables via l'API : le script les signale
  a creer a la main dans l'UI s'ils sont absents de la cible.
- **Membres** : emails des membres du portefeuille source resolus dans le
  workspace cible (`--sans-membres` pour desactiver).
- **Confidentialite** : `privacy_setting` du portefeuille source recopie
  (`--sans-confidentialite` pour desactiver).
- **Projets** (option `--rattacher-projets`) : projets du workspace cible
  rapproches des projets du portefeuille source par le champ `PRJ_CODE`
  (defaut, robuste aux renommages) ou par nom (`--par-nom`), puis ajoutes
  au portefeuille cible.

Le script ne recopie **pas** : le contenu des projets (sections, taches,
sous-taches), les objectifs contenus dans le portefeuille, l'ordre des
elements, et ne peut pas transferer la propriete (le compte executant
devient proprietaire du portefeuille cible).

## Securite

- **Dry-run par defaut** : aucune ecriture sans `--apply`.
- Le bandeau de lancement rappelle toujours la source et la cible.
- La cible est **prod par defaut** (`--env prod`) ; le dry-run complet doit
  donc etre lance depuis un poste autorise par la liste blanche IP, sinon
  il passe en mode degrade (aucune detection d'existant).

## Configuration

Un seul fichier `config.env` (a cote du script, dans un dossier parent, ou
dans `~/.asana/config.env`) :

```
ASANA_TOKEN=<token compte de service>
ASANA_WORKSPACE_SANDBOX=<gid du workspace source>
ASANA_WORKSPACE_PROD=<gid du workspace cible>
ASANA_ENV=sandbox
HTTPS_PROXY=            # optionnel : proxy d'entreprise
```

Si le compte executant n'est present que dans un des deux workspaces,
renseigner un token par environnement (prioritaires sur `ASANA_TOKEN`) :

```
ASANA_TOKEN_SANDBOX=<token du workspace source>
ASANA_TOKEN_PROD=<token du workspace cible, scopes portfolios:read + portfolios:write>
```

Les GID des workspaces se relevent avec `--workspaces` (lecture seule).

Recherché dans cet ordre : variables d'environnement de la session, puis
`config.env`/`.env` a cote du script puis dossiers parents, puis
`~/.asana/config.env`. Verification sans appel reseau :

```
python3 asana_config.py --env prod
```

Ne jamais committer le `config.env` (il contient le token).

## Prerequis

- **Scopes du token** : `portfolios:read` suffit pour lister et simuler ;
  l'execution reelle (`--apply`) exige **`portfolios:write`** et les droits
  sur le workspace cible.
- **Liste blanche IP** : si l'API refuse l'appel depuis le poste (HTTP 403
  apres authentification), lancer depuis le poste autorise, ou passer par
  le proxy d'entreprise (`HTTPS_PROXY`), ou essayer `--ipv4`.

## Usage

```
# lister les portefeuilles du workspace source (lecture seule)
python3 copier-portefeuille.py --liste

# simuler la copie d'un portefeuille (lectures API, aucune ecriture)
python3 copier-portefeuille.py --portfolio <gid|nom>

# avec rattachement des projets cibles
python3 copier-portefeuille.py --portfolio <gid|nom> --rattacher-projets

# executer reellement
python3 copier-portefeuille.py --portfolio <gid|nom> --rattacher-projets --apply
```

Options principales :

| Option | Role |
|--------|------|
| `--portfolio <gid\|nom>` | Portefeuille source (obligatoire sans `--liste`) |
| `--nom <nom>` | Nom du portefeuille cible (defaut : nom du source) |
| `--couleur <valeur>` | Couleur cible (defaut : couleur du source) |
| `--rattacher-projets` | Rattacher les projets cibles correspondants |
| `--par-nom` | Rapprochement des projets par nom seul (defaut : `PRJ_CODE` puis nom) |
| `--sans-membres` | Ne pas copier les membres |
| `--sans-confidentialite` | Ne pas recopier `privacy_setting` |
| `--liste` | Lister les portefeuilles du workspace source (lecture seule) |
| `--source-env <env>` | Environnement source : `sandbox` (defaut) ou `prod` |
| `--env <env>` | Environnement cible : `sandbox` ou `prod` (defaut : `prod`) |
| `--source-workspace <gid>` | Surcharge ponctuelle du workspace source |
| `--workspace <gid>` | Surcharge ponctuelle du workspace cible |
| `--pause <s>` | Pause entre deux ecritures (defaut 0.5) |
| `--json <chemin>` | Rapport JSON du run (defaut : `runs/copie-portefeuille-<date>.json`) |
| `--apply` | Effectuer les ecritures (defaut : dry-run) |
| `--ipv4` | Forcer IPv4 (liste blanche IP) |

Aucune dependance externe : Python 3 standard uniquement (urllib).

## Process de lancement conseille

1. `--liste` pour verifier l'acces au workspace source et relever le GID
   du portefeuille a copier.
2. Dry-run complet depuis le poste autorise : verifier le plan (champs,
   membres, projets rapproches) et le rapport JSON dans `runs/`.
3. Corriger ce qui doit l'etre (champs Personnes a creer a la main,
   emails non resolus, projets sans rapprochement).
4. `--apply`, puis relecture dans l'UI du workspace cible.
5. Re-run `--apply` sans risque : le script est idempotent (deja cree /
   deja rattache / deja membre / deja dans le portefeuille = ignore).
