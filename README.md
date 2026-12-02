# Access it!

[![Tests](https://github.com/YoannRobert/access-it/actions/workflows/tests.yml/badge.svg)](https://github.com/YoannRobert/access-it/actions/workflows/tests.yml)

Projet personnel de prévision des résultats des courses cyclistes amateurs françaises
de la catégorie **Access** (Access 1 à Access 4, Fédération française de cyclisme),
pour les régions **Bretagne** et **Pays de la Loire**.

Le projet couvre toute la chaîne d'un projet de données : collecte (scraping et API),
ETL exécuté automatiquement, base de données, tableau de bord, modèle de machine learning,
prévision automatique des courses à venir et suivi des modèles.

## État d'avancement

| Étape | État |
|---|---|
| Collecte des données et ETL (extract, transform, load) | fonctionnel |
| Base PostgreSQL et snapshots S3 | fonctionnel |
| Exécution programmée de l'ETL et de la prévision (GitHub Actions, lundi, mercredi et vendredi) | fonctionnel |
| Modèle de prévision (OpenSkill, XGBoost) et prévision des courses à venir | fonctionnel |
| Suivi des modèles (MLflow) sur un Space Hugging Face privé, dont le suivi des prévisions publiées en conditions réelles | fonctionnel |
| Tableau de bord (Streamlit) sur Hugging Face Spaces, dont la page Prévisions | fonctionnel ([ouvrir le tableau de bord](https://yoannrobert-access-it.hf.space/)) |
| Intégration continue des tests et du lint (GitHub Actions) | fonctionnel |

## Architecture

```mermaid
flowchart LR
    FFC[Pages de résultats FFC] --> E[Extract]
    API[API FFC<br/>régions, comités, clubs] --> E
    SL[Site des listes d'engagés] --> E
    E --> C[(Cache local<br/>HTML + Parquet)]
    C --> T[Transform]
    T --> P[(Parquet<br/>une table par fichier)]
    P --> L[Load<br/>contrôles puis écriture]
    L --> DB[(PostgreSQL)]
    DB --> S[Export] --> S3[(Snapshots S3)]
    AR[(Archives du cache S3)] -- récupération --> C
    C -- envoi --> AR
    SL --> UE[Engagés des<br/>courses à venir]
    P --> UE
    UE --> FC[Prévision<br/>XGBoost]
    P --> FC
    UE --> UF[(Engagés et<br/>prévisions S3)]
    FC --> UF
    S3 --> NB[Notebook de<br/>modélisation]
    NB -- runs --> MF[Serveur MLflow<br/>Space privé]
    UF --> TR[Suivi des<br/>prévisions]
    P --> TR
    TR -- runs --> MF
    MF --> NM[(Projet Neon dédié<br/>base et artefacts)]
```

L'ETL complet (`scripts/etl.py`) récupère d'abord les pages du cache archivées sur S3, puis
enchaîne l'extract, le transform et le load, renvoie le cache sur S3 et exporte un snapshot
de la base. Le workflow GitHub Actions `ETL and Forecasts` l'exécute automatiquement les
lundis, mercredis et vendredis, puis enchaîne la prévision des courses à venir :
lecture des listes d'engagés à partir du lendemain de la dernière course connue, prévision
des places de chaque engagé (probabilités de victoire, de top 3, de top 5 et de top 10),
corrigée selon le nombre de courses récentes de chaque coureur, puis envoi des engagés et des
prévisions sur S3. La page Prévisions du tableau de bord affiche ces prévisions course par
course. Le notebook
`notebooks/retroactive_forecasts_2026.ipynb` a envoyé une fois sur S3 les prévisions
rétroactives de la saison 2026, une paire par semaine.
Le notebook `notebooks/forecast_comparison_2026.ipynb` compare ces prévisions aux
classements officiels : sur 282 courses, le vainqueur figure dans la liste de 10 du modèle
dans 54 % des cas, contre 47 % pour la baseline, sans écart significatif avec une prévision
faite à partir des seuls classés.

Les évaluations du notebook `notebooks/modelling.ipynb` sont enregistrées sur un serveur
MLflow avec `log_evaluation_run` du module `access_it.model.tracking` : un run par variante
évaluée sur une période, avec ses paramètres, ses métriques moyennes et, en artefacts, ses
métriques par course et sa calibration. Le serveur tourne sur un Space Hugging Face privé,
joignable seulement avec un jeton ; sa base et ses artefacts sont dans un projet Neon dédié,
distinct de celui de l'ETL. Son code est dans `app/mlflow/`, déployé par le workflow
`Sync MLflow Space`.

Le dernier step du workflow `ETL and Forecasts` suit les prévisions publiées sur ce serveur
(`scripts/track_forecasts.py`, module `access_it.model.forecast_tracking`) : chaque paire
d'engagés et de prévisions du bucket reçoit un run, avec ses deux fichiers en artefacts, et
chaque saison reçoit un nouveau run dès que ses courses évaluées changent. Cette évaluation en
conditions réelles reprend la mesure du notebook de comparaison (module
`access_it.model.real_conditions`) : prévision publiée la plus récente avant la course,
classés non engagés retirés, rangs recalculés, engagés non classés gardés, courses de plus de
20 engagés classés, avec la baseline approchée en regard.

### Sources

- **Pages de résultats de la FFC** : courses sur route des catégories Access. La saison en
  cours est trouvée par le moteur de recherche du site, par département ; les saisons
  terminées sont aussi interrogées par numéro d'épreuve.
- **API de la FFC** : régions, comités régionaux et départementaux, clubs.
- **Site des listes d'engagés** : catégorie Access de chaque coureur engagé, utilisée pour
  préciser les catégories, et engagés des courses à venir, pour la prévision (adresse définie
  par la variable `STARTLISTS_URL`).

### Étapes de l'ETL

1. **Extract** (`scripts/extract.py`) : télécharge les pages et les met en cache. Une page
   déjà en cache n'est jamais redemandée. Les requêtes sont espacées d'un délai minimal par
   site, et une page en échec est réessayée à l'exécution suivante. Les pages de résultats
   des autres régions (depuis la saison 2026) sont aussi téléchargées, dans un dossier à
   part : elles servent uniquement à trouver le comité des licenciés individuels.
2. **Transform** (`scripts/transform.py`) : analyse les pages en cache, identifie les clubs
   et les coureurs, corrige les erreurs connues des sources, calcule les affiliations et
   l'historique des catégories, puis écrit un fichier Parquet par table.
3. **Load** (`scripts/load.py`) : contrôle les fichiers (clés, clés étrangères, volumes,
   lignes disparues) avant toute écriture, puis met à jour la base en une seule transaction,
   en n'écrivant que les lignes nouvelles ou modifiées.

### Tables

```mermaid
erDiagram
    regional_committees ||--o{ departemental_committees : regroupe
    departements ||--o{ departemental_committees : localise
    departemental_committees ||--o{ clubs : regroupe
    departements ||--o{ races : localise
    races ||--o{ rankings : classe
    riders ||--o{ rankings : obtient
    riders ||--o{ affiliations : "est licencié"
    clubs ||--o{ affiliations : accueille
    riders ||--o{ rider_categories : "a pour catégorie"
```

| Table | Contenu | Clé |
|---|---|---|
| `races` | une course par classement Access d'une épreuve | `race_id` |
| `rankings` | résultat d'un coureur dans une course (ex æquo possibles) | `race_id`, `rider_id` |
| `riders` | coureurs, identifiés par leur UCI ID quand il est valide | `rider_id` |
| `clubs` | clubs (numéro FFC à 7 chiffres) et leurs noms alternatifs | `club_id` |
| `affiliations` | périodes d'appartenance d'un coureur à un club, sans chevauchement | `rider_id`, `start_date` |
| `rider_categories` | périodes de catégorie Access d'un coureur (catégorie inconnue possible) | `rider_id`, `start_date` |
| `departements`, `regional_committees`, `departemental_committees` | référentiels de la FFC | identifiants FFC |

Les tables `affiliations` et `rider_categories` n'ont pas de date de fin : une période se
termine la veille de la période suivante du même coureur, ou est toujours en cours.

## Installation

Python 3.12 ou plus récent est requis. Depuis la racine du dépôt :

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Pour lancer le tableau de bord en local, installer aussi ses dépendances :

```bash
pip install -e ".[dashboard]"
```

Pour lancer la prévision ou le suivi des modèles en local, installer aussi les dépendances
du modèle :

```bash
pip install -e ".[ml]"
```

## Configuration

Les variables d'environnement sont lues dans un fichier `.env` à la racine du dépôt (jamais
versionné). Toutes sont obligatoires.

| Variable | Rôle |
|---|---|
| `DATABASE_URL` | URL SQLAlchemy de la base PostgreSQL (`postgresql+psycopg://...`) |
| `AWS_ENDPOINT_URL_S3` | adresse du stockage S3 des snapshots et des archives du cache |
| `AWS_ACCESS_KEY_ID` | clé d'accès du stockage S3 |
| `AWS_SECRET_ACCESS_KEY` | clé secrète du stockage S3 |
| `AWS_REGION` | région du stockage S3 |
| `S3_BUCKET` | bucket des snapshots et des archives du cache |
| `STARTLISTS_URL` | adresse du site des listes d'engagés |
| `SQL_INFO` | facultative : `true` pour afficher les requêtes SQL |
| `ACCESS_IT_CACHE` | facultative : dossier du cache (par défaut `~/.access-it/cache`) |
| `MLFLOW_TRACKING_URI` | facultative, pour le suivi des modèles : adresse du serveur MLflow (`https://yoannrobert-access-it-mlflow.hf.space`) |
| `MLFLOW_TRACKING_TOKEN` | facultative, pour le suivi des modèles : jeton Hugging Face à portée fine, en lecture sur le Space MLflow |
| `MLFLOW_DISABLE_TELEMETRY` | facultative : `true` pour couper l'envoi de statistiques d'usage de MLflow |
| `MLFLOW_SPACE_ID` | facultative, définie par le workflow : identifiant du Space MLflow (`YoannRobert/access-it-mlflow`) à réveiller avant le suivi des prévisions ; demande un jeton en écriture sur ce Space |

Une base PostgreSQL locale peut être lancée avec Docker pour les essais (voir
`local_db_dev/README.md`) :

```bash
docker compose -f local_db_dev/compose.yaml up -d
```

## Utilisation

Toutes les commandes se lancent depuis la racine du dépôt.

| Commande | Effet |
|---|---|
| `python scripts/etl.py` | ETL complet : récupération du cache, extract, transform, load, envoi du cache, puis snapshot de la base (`--no-cache-sync`, `--no-snapshot-export`) |
| `python scripts/extract.py` | téléchargement des pages et des référentiels |
| `python scripts/transform.py` | construction des tables (fichiers Parquet) |
| `python scripts/load.py` | contrôles, puis écriture dans la base |
| `python scripts/export_database_to_s3_bucket.py` | snapshot de la base sur S3 (10 conservés) |
| `python scripts/download_latest_snapshot.py` | téléchargement du snapshot S3 le plus récent (`-d DOSSIER` ou `-c` pour le cache) |
| `python scripts/restore_database_from_s3_bucket.py` | restauration de la base depuis un snapshot S3 (`--list`, `--key`, `--yes`) |
| `python scripts/sync_cache.py {pull,push}` | synchronisation des pages du cache avec S3 (5 archives conservées) |
| `python scripts/extract_upcoming_entries.py` | engagés des courses à venir, à partir du lendemain de la dernière course (`--start-date`, `--output FICHIER`) |
| `python scripts/forecast_upcoming_races.py --entries FICHIER` | prévision des places des engagés (`--output FICHIER`) ; demande l'extra `ml` |
| `python scripts/export_upcoming_entries_and_forecasts_to_s3_bucket.py --entries FICHIER --forecasts FICHIER` | envoi des engagés et des prévisions sur S3 (200 de chaque sorte conservés) |
| `python scripts/track_forecasts.py` | suivi des prévisions publiées et de leur évaluation en conditions réelles avec MLflow ; demande l'extra `ml` |
| `python scripts/check_startlist_matches.py` | contrôle des identifications de secours des listes d'engagés (lecture seule) |
| `python scripts/prune_stale_rows.py` | simulation du nettoyage des coureurs obsolètes ; `--apply` pour supprimer |
| `python -m access_it.etl.load.schema {create,drop,reset}` | création, suppression ou réinitialisation des tables |
| `streamlit run app/dashboard/streamlit_app.py` | tableau de bord en local, sans Docker |
| `docker build -f app/dashboard/Dockerfile -t access-it-dashboard .` | construction de l'image du tableau de bord, celle du Space |
| `docker run --rm -p 7860:7860 --env-file .env access-it-dashboard` | tableau de bord dans son image, sur http://localhost:7860 |

Ne lancez pas le load après un extract seul : l'extract remplace les fichiers Parquet des
clubs et des référentiels, que seul le transform complète. La
[procédure d'exploitation](docs/exploitation.md) décrit l'exécution sur GitHub Actions, les
messages de l'ETL, les contrôles bloquants, le nettoyage de la base, l'exploitation du
tableau de bord, la prévision des courses à venir et le serveur MLflow.

Pour le développement du tableau de bord, la commande suivante monte son code dans le
conteneur et recharge la page à chaque modification :

```bash
docker run --rm -p 7860:7860 --env-file .env \
  -v "$PWD/app/dashboard:/home/user/app/app/dashboard" \
  access-it-dashboard --server.runOnSave=true --server.fileWatcherType=poll
```

## Tests et lint

```bash
python -m pytest tests -q -m "not regression"
```

Les tests du tableau de bord (`tests/dashboard`) demandent l'extra `dashboard` ; sans lui, ils
ne sont pas collectés. Les tests du modèle (`tests/features`, `tests/model`) demandent
l'extra `ml` ; ceux du suivi enregistrent leurs runs dans une base SQLite temporaire, sans
réseau.

Le test de non-régression du transform compare les sorties du code à une référence, à
partir d'entrées figées (dossier `~/.access-it/regression`) :

```bash
python tests/regression/transform_regression.py freeze      # fige les entrées actuelles
python tests/regression/transform_regression.py baseline    # crée la référence
python tests/regression/transform_regression.py compare     # compare le code actuel à la référence
```

La référence est à régénérer (`baseline --overwrite`) après chaque changement volontaire des
sorties du transform.

Le lint utilise ruff, avec les règles et la version fixées dans `pyproject.toml` :

```bash
ruff check .
```

Le workflow GitHub Actions « Tests » (`.github/workflows/tests.yml`) lance le lint puis les
tests unitaires (hors test de non-régression) sur Python 3.12, avec les extras `dev`, `ml` et
`dashboard`, à chaque push et à chaque pull request sur `main`, et à la demande. Les tests
n'ont besoin ni du fichier `.env` ni du réseau. Le test de non-régression reste à lancer en
local, car ses entrées figées ne sont pas dans le dépôt.

## Pistes

Points reportés, sans date prévue :

- dette à faible priorité :
  - le load ne supprime jamais une course ni un résultat absents des fichiers Parquet, et ne
    met pas à jour les lignes existantes de `races` et `rankings` : une course recatégorisée ou
    retirée par le transform reste inchangée dans la base ;
  - `select_recent_results` ignore, sans le signaler, une course dont la date manque ;
  - `check_entries` ne contrôle pas qu'un engagé a un `rider_id` ;
- page Prévisions du tableau de bord : afficher le résultat réel à côté des prévisions des
  courses passées ;
- tests de l'export : mettre en commun les faux clients S3 (`FakeS3Client`), aujourd'hui copiés
  dans plusieurs fichiers de test.

## Licence

MIT (voir `LICENSE`).