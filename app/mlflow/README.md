---
title: Access it! MLflow
sdk: docker
app_port: 7860
license: mit
short_description: Serveur MLflow pour le projet Access it!
---

# Access it! MLflow

Serveur de suivi MLflow du projet [Access it!](https://github.com/YoannRobert/access-it) :
il conserve les essais de modélisation (paramètres, métriques et tables de résultats)
pour les comparer entre eux.

- Accès privé : le Space n'est joignable qu'avec un jeton Hugging Face autorisé à le lire,
  passé au client MLflow par la variable `MLFLOW_TRACKING_TOKEN`.
- Stockage : les runs sont enregistrés dans une base PostgreSQL et les artefacts dans
  un bucket de stockage objet, tous deux dans un projet Neon dédié.
- Configuration : le code de ce Space est synchronisé depuis le dossier `app/mlflow/`
  du dépôt ; la procédure d'exploitation du dépôt décrit les secrets et la mise à jour.
