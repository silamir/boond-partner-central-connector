# Politique de sécurité

## Signaler une vulnérabilité

Si vous découvrez une faille de sécurité, **ne créez pas d'issue publique**.

Envoyez un rapport à **[security@silamir.com](mailto:security@silamir.com)** avec :

- Une description claire de la vulnérabilité
- Les étapes permettant de la reproduire
- L'impact potentiel
- Toute proposition de correctif si vous en avez une

Vous recevrez un accusé de réception sous **48 heures ouvrées** et un retour sur le traitement sous **5 jours ouvrés**.

## Périmètre

- Toute version supportée du code de ce dépôt
- Les dépendances directement contrôlées par ce dépôt

## Bonnes pratiques internes

- Aucun secret en clair dans le dépôt — la CI exécute [Gitleaks](https://github.com/gitleaks/gitleaks) à chaque push et PR
- Les secrets locaux vivent dans `.env` (jamais commit) — un `.env.example` documente les variables attendues
- Les dépendances sont surveillées par Dependabot : mises à jour de version
  (`.github/dependabot.yml`) et alertes + correctifs de vulnérabilité, ces
  derniers à activer explicitement par dépôt — voir la section « Actions à
  faire une seule fois » du [README](./README.md)
- Les commits sont validés via pre-commit + commitlint
