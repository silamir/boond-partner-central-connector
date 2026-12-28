# Outillage du template

Inventaire de tous les outils utilisés par ce dépôt : à quoi chacun sert, et où
le configurer. Un outil absent de cette liste ne devrait pas tourner dans la CI.

> Ce document décrit l'outillage **du template**. Un projet dérivé y ajoute ses
> propres outils (framework de test, linters de sa stack) — les référencer ici
> évite qu'un nouvel arrivant découvre un outil en lisant un échec de CI.

## Versions et environnement

| Outil | Usage | Config |
|---|---|---|
| [mise](https://mise.jdx.dev) | Gestionnaire de versions polyglotte (successeur d'asdf) : une seule installation pin Python, Node, Go, Terraform… Source de vérité unique pour le local **et** la CI. | `mise.toml` |
| [EditorConfig](https://editorconfig.org) | Conventions d'édition partagées entre IDE : indentation, encodage, fins de ligne. Lu aussi par `shfmt`. | `.editorconfig` |

## Hooks locaux

| Outil | Usage | Config |
|---|---|---|
| [pre-commit](https://pre-commit.com) | Framework qui orchestre les hooks git. Installé par `./scripts/setup-git.sh`, rejoué intégralement en CI pour que local et CI ne divergent pas. En CI, il vient du groupe uv `pre-commit` (version et hashes dans `uv.lock`). | `.pre-commit-config.yaml` |
| [pre-commit-hooks](https://github.com/pre-commit/pre-commit-hooks) | Vérifications de base : espaces en fin de ligne, fin de fichier, validité YAML/JSON/TOML, gros fichiers, clés privées, conflits de merge. | idem |

## Détection de secrets

| Outil | Usage | Config |
|---|---|---|
| [gitleaks](https://github.com/gitleaks/gitleaks) | Détection de secrets, en pre-commit **et** sur l'historique complet en CI (plus scan hebdomadaire). L'allowlist est volontairement minimale : chaque chemin exclu est un angle mort. | `.gitleaks.toml` |
| [trufflehog](https://github.com/trufflesecurity/trufflehog) | Second moteur de détection de secrets, via Qlty. Complémentaire de gitleaks : les deux ont des jeux de règles différents. | `.qlty/qlty.toml` |
| [GitHub Secret Protection](https://docs.github.com/en/code-security/secret-scanning/introduction/about-push-protection) | Secret scanning et **push protection** côté serveur : bloque un secret au push, là où un hook se contourne et où la CI arrive trop tard. Payant, à activer par dépôt. | réglages du dépôt |

## Qualité de code

| Outil | Usage | Config |
|---|---|---|
| [Qlty CLI](https://docs.qlty.sh) | Orchestrateur unique de 70+ linters et formatters, plus la détection de duplication et de complexité. C'est lui qui exécute la plupart des outils ci-dessous. | `.qlty/qlty.toml` |
| [Qlty Cloud](https://qlty.sh) | Commentaires de PR, gates de couverture et suivi de la maintenabilité dans le temps. Connecté via GitHub App, sans secret à gérer (OIDC). | GitHub App |
| [markdownlint](https://github.com/DavidAnson/markdownlint/blob/main/doc/Rules.md) | Lint Markdown. Les règles vivent dans un fichier partagé plutôt que dans les options des outils, pour que le hook et Qlty appliquent le même jeu. | `.markdownlint.json` |
| [markdownlint-cli](https://github.com/igorshubovych/markdownlint-cli) | Le binaire lancé par le hook pre-commit. | `.pre-commit-config.yaml` |
| [yamllint](https://yamllint.readthedocs.io) | Lint YAML. Configuré pour coller aux conventions réelles du dépôt plutôt qu'à ses défauts (pas de `---`, un espace avant un commentaire de fin de ligne). | `.yamllint.yaml` |
| [editorconfig-checker](https://github.com/editorconfig-checker/editorconfig-checker) | Vérifie que les fichiers respectent `.editorconfig`. Attention : toute extension absente du glob 2 espaces retombe sur `indent_size = 4` et échoue. | `.pre-commit-config.yaml` |
| [ShellCheck](https://www.shellcheck.net) | Analyse statique des scripts shell, y compris les blocs `run:` des workflows. | `.qlty/qlty.toml` |
| [shfmt](https://github.com/mvdan/sh) | Formatage des scripts shell. Lit `.editorconfig`, donc aligné sur les mêmes conventions. | idem |
| [actionlint](https://github.com/rhysd/actionlint) | Lint **syntaxique** des workflows GitHub Actions : expressions invalides, clés inconnues, conditions mortes. | idem |
| [zizmor](https://docs.zizmor.sh) | Analyse de **sécurité** des workflows : injection de template, permissions trop larges, artifact poisoning, actions non épinglées. Ce qu'actionlint ne voit pas. | idem |

## Dépendances et vulnérabilités

| Outil | Usage | Config |
|---|---|---|
| [Dependabot](https://docs.github.com/en/code-security/dependabot) | Mises à jour de version (actions GitHub, hooks pre-commit, uv, npm) et, si activées par dépôt, alertes et correctifs de vulnérabilité. Cooldown de 3 jours par défaut. | `.github/dependabot.yml` |
| [dependency-review-action](https://github.com/actions/dependency-review-action) | Bloque une PR qui ajoute une dépendance vulnérable. Relève de GitHub Code Security sur dépôt privé, d'où le skip par défaut. | `.github/workflows/dependency-review.yml` |
| [osv-scanner](https://google.github.io/osv-scanner/) | Vulnérabilités des dépendances d'après la base OSV.dev, via Qlty. Indépendant des produits GitHub payants. | `.qlty/qlty.toml` |
| `mise-outdated` (interne) | Dependabot ne supporte pas mise : ce workflow relève mensuellement les runtimes en retard et tient à jour une issue, sans ouvrir de PR. | `.github/workflows/mise-outdated.yml` |

## Commits et releases

| Outil | Usage | Config |
|---|---|---|
| [Conventional Commits](https://www.conventionalcommits.org) | Convention de message `type(scope): sujet`. C'est elle qui permet de dériver la version automatiquement. Alias `git feat`, `git fix`… installés par `setup-git.sh`. | `.gitmessage`, `scripts/setup-git.sh` |
| [commitlint](https://commitlint.js.org) | Valide les messages de commit, en `commit-msg` **et** en CI. Les versions des deux côtés doivent rester alignées, sinon un commit peut passer d'un côté et échouer de l'autre. En CI, `npm ci` l'installe depuis `package-lock.json` (hashes vérifiés). | `commitlint.config.cjs`, `package.json` |
| `pr-title` (interne) | Valide le **titre de la PR**, qui devient le message du commit après un squash et que commitlint ne voit pas. Six lignes de shell, aucune action tierce. | `.github/workflows/pr-title.yml` |
| [release-please](https://github.com/googleapis/release-please) | Agrège les Conventional Commits en une PR de release : tag SemVer, release notes, `CHANGELOG.md`. Déclenchement manuel uniquement. | `.release-please-config.json` |
| [SemVer](https://semver.org) | Schéma de version : `feat` → mineure, `fix` → patch, `!`/`BREAKING CHANGE` → majeure. | `.release-please-manifest.json` |
| [Keep a Changelog](https://keepachangelog.com) | Format du `CHANGELOG.md`, généré par release-please. | `CHANGELOG.md` |

## Supply-chain et gouvernance GitHub

| Outil | Usage | Config |
|---|---|---|
| [OpenSSF Scorecard](https://github.com/ossf/scorecard) | Note ~18 critères d'hygiène supply-chain (protection de branche, épinglage des actions, gestion des dépendances). Nécessite un PAT sur dépôt privé. | `.github/workflows/scorecard.yml` |
| [CodeQL](https://codeql.github.com) | Analyse statique (SAST) du code Python et des workflows, sur chaque PR, chaque push sur `main` et chaque semaine. Relève de GitHub Code Security sur dépôt privé, d'où le skip par défaut. | `.github/workflows/codeql.yml` |
| [Atheris](https://github.com/google/atheris) | Fuzzing guidé par la couverture des fonctions qui lisent du texte saisi (rapprochement d'entreprises). 1 min par PR, 10 min par semaine. Wheels Linux x86-64 uniquement. | `fuzz/`, `.github/workflows/fuzz.yml` |
| [Rulesets GitHub](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets) | Protections côté serveur : reviews requises, checks requis, historique linéaire, format des messages de commit et des noms de branche. Remplacent la « branch protection ». | réglages du dépôt ou de l'org |
| [CODEOWNERS](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners) | Assignation automatique des reviewers selon les chemins modifiés. Une équipe inexistante rend le fichier silencieusement inopérant. | `.github/CODEOWNERS` |
| [label-sync](https://github.com/EndBug/label-sync) | Synchronise les labels du dépôt depuis un fichier, et supprime ceux qui n'y figurent pas. Tout label dont un outil dépend doit donc y être déclaré. | `.github/labels.yml` |
| [Upload SARIF](https://docs.github.com/en/code-security/code-scanning/integrating-with-code-scanning/uploading-a-sarif-file-to-github) | Remonte les findings (gitleaks, Scorecard) dans l'onglet Security au lieu de les laisser dans un artefact. Relève de GitHub Code Security sur dépôt privé. | `gitleaks.yml`, `scorecard.yml` |

Côté permissions, chaque workflow est en lecture seule au niveau global ; un
droit d'écriture se déclare sur le seul job qui en a besoin (check
`Token-Permissions` de Scorecard).

## Actions GitHub utilisées

Toutes épinglées **par SHA de commit**, avec la version en commentaire de fin de
ligne — c'est Dependabot qui bumpe le SHA. Ne jamais revenir à un tag : le check
`Pinned-Dependencies` de Scorecard le sanctionne, et l'organisation peut exiger
l'épinglage SHA, auquel cas un tag fait échouer le workflow.

| Action | Usage |
|---|---|
| [actions/checkout](https://github.com/actions/checkout) | Récupère le code. `persist-credentials: false` partout où le job ne pousse pas, pour ne pas laisser le token dans `.git/config`. |
| [actions/cache](https://github.com/actions/cache) | Cache les environnements de hooks pre-commit — c'est la différence entre une CI de 20 s et de 1 min 40. |
| [actions/upload-artifact](https://github.com/actions/upload-artifact) | Conserve les rapports SARIF et les entrées qui font planter le fuzzing en artefact. |
| [jdx/mise-action](https://github.com/jdx/mise-action) | Installe mise et les runtimes de `mise.toml` sur le runner. |
| [qltysh/qlty-action](https://github.com/qltysh/qlty-action) | Installe la CLI Qlty et publie la couverture de tests. |
| [github/codeql-action](https://github.com/github/codeql-action) | `init` + `analyze` pour CodeQL, `upload-sarif` pour l'ingestion des autres rapports dans Code scanning. |
| [ossf/scorecard-action](https://github.com/ossf/scorecard-action) | Exécute Scorecard et produit le SARIF. |
| [actions/dependency-review-action](https://github.com/actions/dependency-review-action) | Compare les manifests avant/après une PR. |
| [googleapis/release-please-action](https://github.com/googleapis/release-please-action) | Crée et met à jour la PR de release. |
| [EndBug/label-sync](https://github.com/EndBug/label-sync) | Applique `labels.yml`. |

## Agents de code et CLI

| Outil | Usage | Config |
|---|---|---|
| [AGENTS.md](https://agents.md) | Standard cross-vendor d'instructions pour les agents de code (Claude Code, Cursor, Aider, Codex…). Source unique ; `CLAUDE.md` y renvoie. | `AGENTS.md` |
| [GitHub CLI (`gh`)](https://cli.github.com) | Utilisé par le bootstrap (rulesets, secrets, variables) et par le workflow `mise-outdated` pour tenir son issue à jour. | — |
| [jq](https://jqlang.github.io/jq/) | Filtrage JSON dans les workflows. Préinstallé sur les runners GitHub. | — |

## Ce qui a été écarté, et pourquoi

| Outil | Décision |
|---|---|
| [Renovate](https://docs.renovatebot.com) | Évalué puis écarté pour ce template : il ne fermait que trois trous (`mise.toml` et deux versions en variables de workflow) au prix d'un outil de plus et d'un PAT à gérer. Reste le bon choix dès qu'un projet a une vraie stack (Docker, Terraform, lockfiles). |
| [pre-commit/action](https://github.com/pre-commit/action) | Déclarée « maintenance-only » par ses auteurs. Remplacée par `uv sync --only-group pre-commit` + `actions/cache` : une action tierce de moins, et la version comme les hashes viennent de `uv.lock`. |
| [gitleaks-action](https://github.com/gitleaks/gitleaks-action) | Exige un secret `GITLEAKS_LICENSE` pour tout dépôt appartenant à une organisation. On utilise le binaire officiel, vérifié par checksum. |
