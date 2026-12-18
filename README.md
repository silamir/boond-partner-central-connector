# Silamir — Template de projet

[![Maintainability](https://qlty.sh/badges/cf4366de-e78d-4931-886b-54091417b676/maintainability.svg)](https://qlty.sh/gh/silamir/projects/template)
[![Code Coverage](https://qlty.sh/badges/cf4366de-e78d-4931-886b-54091417b676/coverage.svg)](https://qlty.sh/gh/silamir/projects/template)

Template de base pour démarrer un nouveau projet Silamir avec les garde-fous standard :

- 🔐 **Gitleaks** — détection de secrets (pre-commit + CI + scan hebdomadaire)
- 🏅 **OpenSSF Scorecard** — score d'hygiène supply-chain (CI + scan hebdomadaire)
- 🚧 **Dependency Review** — bloque les PR qui introduisent une dépendance vulnérable
- 💎 **Qlty** — qualité de code multi-langages (linters, formatters, smells, métriques) + couverture de tests
- 👥 **CODEOWNERS** — assignation automatique des reviewers
- 🏷️ **Labels standards** — synchronisés depuis `.github/labels.yml` (sync auto sur push)
- 📓 **CHANGELOG.md** — format Keep a Changelog, prêt pour automatisation release-please
- 🚀 **release-please** — tag SemVer + release notes + CHANGELOG auto (déclenchement manuel)
- 🔧 **mise.toml** — pin de version des runtimes (Python, Node, …), source unique pour local + CI
- ✍️ **`.gitmessage` + alias** — `git feat`, `git fix`, … pour respecter Conventional Commits sans effort
- 🤖 **AGENTS.md + CLAUDE.md** — instructions cross-vendor pour les agents IA (Claude Code, Cursor, Aider…)
- 📝 **EditorConfig** — conventions d'indentation et d'encodage
- 🪝 **Pre-commit** — hooks de formatage, validation YAML/JSON/TOML, gros fichiers, clés privées
- ✅ **Commitlint + Conventional Commits** — historique propre et lisible
- 🤖 **Dependabot** — surveillance des dépendances (GitHub Actions, hooks pre-commit)
- 🛡️ **CI GitHub Actions** — pre-commit + gitleaks + commitlint sur chaque PR
- 📌 **Actions épinglées par SHA** — supply-chain vérifiable, bumps gérés par Dependabot
- 🔎 **zizmor** — analyse de sécurité des workflows (au-delà du lint syntaxique)
- 📄 **Issue / PR templates** — formulaires structurés

> 📘 **[docs/OUTILS.md](./docs/OUTILS.md)** — inventaire de tous les outils
> ci-dessus : à quoi chacun sert en deux lignes, où le configurer, et le lien
> vers sa documentation. Y compris ce qui a été écarté et pourquoi.

## Utilisation

### Option 1 — Via le bouton "Use this template" sur GitHub

1. Clique sur **Use this template** → **Create a new repository**
2. Clone ton nouveau dépôt
3. Suis la section [Bootstrap local](#bootstrap-local)

### Option 2 — Via `gh`

```bash
gh repo create mon-projet --template silamir/template --private --clone
cd mon-projet
```

## Bootstrap local

```bash
# 1. Installer pre-commit (une seule fois sur ta machine)
pipx install pre-commit   # ou: brew install pre-commit

# 2. Configurer le dépôt (template de commit, alias, hooks)
./scripts/setup-git.sh

# 3. (optionnel) lancer une première passe sur tout le repo
pre-commit run --all-files
```

## Personnaliser après clonage

Checklist des éléments à mettre à jour quand on bootstrap un **nouveau projet**
depuis ce template. Aucun de ces fichiers ne bloque la CI s'il reste tel quel,
mais ils porteront alors les valeurs du template au lieu des tiennes.

| Fichier | À modifier |
|---|---|
| `README.md` | Remplacer ce contenu par celui du projet (nom, description, démarrage). **Remplacer l'identifiant des badges Qlty** par celui du projet (Qlty Cloud → *Settings → Badges*) : ceux du template affichent les notes du template, pas les tiennes. |
| `AGENTS.md` § « À propos du projet » | Décrire le projet (stack effective, équipe, liens Slack/Linear). |
| `.github/CODEOWNERS` | Remplacer le placeholder `@silamir/maintainers` par la vraie équipe. Décommenter les blocs par domaine si pertinents. |
| `mise.toml` | Garder uniquement les runtimes utilisés ; décommenter ceux dont le projet a besoin (`go`, `terraform`, etc.). |
| `CHANGELOG.md` | Supprimer l'entrée d'initialisation. Release-please prendra ensuite la main. |
| `.release-please-manifest.json` | Laisser à `0.0.0` sauf si le projet reprend un historique de versions existant. |
| `.release-please-config.json` | **Remplacer `"package-name": "silamir-template"`** par le nom du projet — sinon les releases sortent sous le nom du template. |
| `LICENSE` | Mettre à jour l'année de copyright si nécessaire. Si le projet n'est pas propriétaire, remplacer par la licence appropriée. |
| `.github/dependabot.yml` | Décommenter l'écosystème applicatif du projet (`npm`, `uv`, `gomod`…). Les blocs `github-actions` et `pre-commit` sont valables tels quels. |
| `commitlint.config.cjs` | Optionnel — ajuster `scope-enum` si le projet veut un scope contraint. |
| `.gitleaks.toml` | Ajouter des allowlists projet si nécessaire (chemins de fixtures, formats spécifiques). |
| `.qlty/qlty.toml` | Activer les plugins de la stack du projet (`qlty plugins enable <plugin>`) ou retirer ceux non utilisés. |
| `.github/workflows/qlty-coverage.yml` | Adapter la section « Run tests with coverage » à la stack du projet et retirer la ligne `if: false`. |

### Actions à faire une seule fois sur le repo GitHub

Requiert les droits d'admin sur le dépôt.

> 💡 **À privilégier : poser les rulesets au niveau de l'organisation.**
> Un ruleset d'organisation (`gh api orgs/silamir/rulesets`) s'applique à tous
> les dépôts d'un coup et supprime les étapes 1 et 2 ci-dessous pour chaque
> nouveau projet. Les commandes par dépôt ne restent utiles que pour un projet
> qui doit s'écarter du standard.

```bash
REPO=silamir/<projet>

# 1. Ruleset de protection de main.
#    Remplace l'ancienne « branch protection » : GitHub pousse les rulesets
#    comme voie unique et propose depuis août 2026 la migration automatique
#    des règles existantes. Un seul ruleset porte ici la protection de la
#    branche ET le backstop Conventional Commits côté serveur (utile quand un
#    commit arrive de GitHub Desktop ou d'un client qui contourne les hooks).
cat > /tmp/ruleset-main.json <<'JSON'
{
  "name": "Protection de main",
  "target": "branch",
  "enforcement": "active",
  "conditions": { "ref_name": { "include": ["~DEFAULT_BRANCH"], "exclude": [] } },
  "rules": [
    { "type": "deletion" },
    { "type": "non_fast_forward" },
    { "type": "required_linear_history" },
    {
      "type": "pull_request",
      "parameters": {
        "required_approving_review_count": 1,
        "dismiss_stale_reviews_on_push": true,
        "require_code_owner_review": true,
        "require_last_push_approval": false,
        "required_review_thread_resolution": true,
        "allowed_merge_methods": ["squash", "merge"]
      }
    },
    {
      "type": "required_status_checks",
      "parameters": {
        "strict_required_status_checks_policy": true,
        "required_status_checks": [
          { "context": "Pre-commit hooks" },
          { "context": "Scan for secrets" },
          { "context": "Lint PR commits" },
          { "context": "Titre de PR" },
          { "context": "Qlty check" }
        ]
      }
    },
    {
      "type": "commit_message_pattern",
      "parameters": {
        "name": "Conventional Commits",
        "pattern": "^(build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test)(\\(.+\\))?!?: .+",
        "operator": "regex",
        "negate": false
      }
    }
  ]
}
JSON
gh api "repos/$REPO/rulesets" -X POST --input /tmp/ruleset-main.json

# 2. Ruleset de nommage des branches : refuse la création d'une branche qui
#    ne respecte pas <type>/<description>. Exclut main et les branches de bots.
cat > /tmp/ruleset-branches.json <<'JSON'
{
  "name": "Naming convention sur les branches",
  "target": "branch",
  "enforcement": "active",
  "conditions": {
    "ref_name": {
      "include": ["~ALL"],
      "exclude": [
        "refs/heads/main",
        "refs/heads/dependabot/**",
        "refs/heads/release-please--**"
      ]
    }
  },
  "rules": [
    {
      "type": "branch_name_pattern",
      "parameters": {
        "name": "Conventional branches",
        "pattern": "^(build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test)/[a-z0-9._-]+$",
        "operator": "regex",
        "negate": false
      }
    }
  ]
}
JSON
gh api "repos/$REPO/rulesets" -X POST --input /tmp/ruleset-branches.json

# 3. Commit de squash titré par la PR. Par défaut, une PR d'un seul commit
#    arrive sur main sous le message de ce commit, et non sous son titre —
#    celui que vérifie le workflow pr-title.yml. Suppression automatique des
#    branches fusionnées (désactivée par défaut sur GitHub). Contrôlés par le
#    robot de conformité (règles repo-squash-pr-title et
#    repo-delete-branch-on-merge).
gh api "repos/$REPO" -X PATCH \
  -f squash_merge_commit_title=PR_TITLE \
  -f squash_merge_commit_message=COMMIT_MESSAGES \
  -F delete_branch_on_merge=true

# 4. Synchroniser les labels standards depuis .github/labels.yml
gh workflow run label-sync

# 5. Releases immuables (GA depuis octobre 2025) : verrouille les assets et
#    les tags publiés, et ajoute des attestations signées. Complément direct
#    de release-please. Activable aussi au niveau de l'organisation.
gh api "repos/$REPO" -X PATCH -F immutable_releases=true

# 6. Politique Actions : exiger l'épinglage par SHA. Tous les workflows du
#    template sont déjà épinglés, cette politique interdit toute régression.
#    À poser de préférence une fois pour toute l'organisation, dans
#    Settings > Actions > General > Allowed actions.

# 7. Sécurité GitHub. Ces deux briques sont GRATUITES sur tous les plans, y
#    compris en privé — les activer systématiquement :
gh api -X PUT "repos/$REPO/vulnerability-alerts"      # alertes Dependabot
gh api -X PUT "repos/$REPO/automated-security-fixes"  # security updates
#
#    Deux autres sont payantes sur le plan Team (facturation à l'usage, par
#    committer actif) et éteintes par défaut :
#      - GitHub Secret Protection → secret scanning + PUSH PROTECTION, qui
#        bloque un secret côté serveur au push. Plus fort que le hook
#        pre-commit et que le scan CI, qui arrivent tous deux trop tard.
#      - GitHub Code Security → code scanning, dependency review, ingestion
#        SARIF dans l'onglet Security.
#    Une fois Code Security activé sur le dépôt, l'annoncer aux workflows —
#    sans cette variable, dependency-review et les deux uploads SARIF se
#    skippent (par défaut sûr) :
gh variable set CODE_SECURITY_ENABLED --repo "$REPO" --body true

# 8. (dépôt privé) Scorecard interroge l'API GraphQL, inaccessible au
#    GITHUB_TOKEN par défaut sur un dépôt privé. Sans ces deux valeurs, le
#    workflow échoue à chaque cron. Sinon, laisser tel quel : il se skippe.
gh variable set SCORECARD_ENABLED --repo "$REPO" --body true
gh secret   set SCORECARD_TOKEN   --repo "$REPO"   # PAT classique, scope repo

# 9. (optionnel) Provisionner un PAT pour que la CI tourne sur la release PR
#    → créer un fine-grained PAT (scopes : contents:write, pull-requests:write)
#    → l'ajouter en secret du repo nommé RELEASE_PLEASE_TOKEN
#    → décommenter la ligne `token:` dans .github/workflows/release-please.yml
```

## Usage au quotidien

### Faire un commit

```bash
git feat auth "ajouter le login SSO"        # → feat(auth): ajouter le login SSO
git fix api "corriger la pagination"        # → fix(api): corriger la pagination
git docs "documenter la procédure release"  # → docs: documenter la procédure release

# Message multi-ligne (corps + footer + BREAKING CHANGE)
git commit                                  # ouvre l'éditeur avec .gitmessage
```

Types disponibles (utilisables comme alias git) : `feat`, `fix`, `docs`,
`style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`.

### Ouvrir une Pull Request

```bash
git checkout -b feat/ma-feature   # convention : <type>/<description>
# ... travail + commits ...
git push -u origin feat/ma-feature
gh pr create                       # template .github/PULL_REQUEST_TEMPLATE.md préchargé
```

Le **titre de la PR** suit la même convention que les commits —
`type(portée): description`, 100 caractères au plus, sans point final : après
un squash, c'est lui qui devient le message du commit sur `main`. Le numéro de
ticket va dans le nom de la branche et la description de la PR. Convention
complète : [wiki](https://github.com/silamir/silamir/wiki/Compliance-Controle-pr-title-lint).

La PR doit passer tous les checks CI avant merge :
**Pre-commit hooks**, **Scan for secrets** (gitleaks), **Lint PR commits**
(commitlint), **Titre de PR**, **Qlty check**. **Scorecard analysis** et **Dependency review**
se skippent selon la visibilité du dépôt et les produits GitHub activés — un
check « skipped » est traité comme un succès par les rulesets.

### Préparer une release

```bash
gh workflow run release-please
```

Le workflow ouvre / met à jour une PR `chore: release X.Y.Z` qui contient
le `CHANGELOG.md` mis à jour et le bump dans le manifest. Merger cette PR
crée le tag SemVer + la release GitHub avec les release notes.

> La version est dérivée des Conventional Commits : `feat` → minor, `fix`
> → patch, `feat!` / `BREAKING CHANGE` → major. Les commits `chore`/`ci`/
> `refactor` etc. ne déclenchent pas de release par eux-mêmes.

### Mettre à jour les labels du repo

```bash
# 1. Éditer .github/labels.yml
# 2. Push sur main : le workflow label-sync s'exécute automatiquement
#    et supprime tout label absent du fichier.

# Ou en local pour forcer un sync sans modifier labels.yml :
gh workflow run label-sync
```

### Scanner les secrets localement

```bash
gitleaks detect --redact --verbose --config .gitleaks.toml
```

Le scan tourne déjà à chaque `git commit` via pre-commit. Cette commande
sert à scanner l'historique complet sans commit.

### Qualité de code & couverture (Qlty)

[Qlty](https://qlty.sh) unifie linters, auto-formatters, détection de
duplication / smells et publication de couverture de tests. Une seule CLI
orchestre 70+ outils pour 40+ langages.

```bash
# Installation locale (une seule fois sur la machine)
curl https://qlty.sh | sh        # macOS / Linux
# Windows : powershell -c "iwr https://qlty.sh | iex"

# Au quotidien
qlty check                       # lint des fichiers changés
qlty check --all                 # lint complet
qlty fmt                         # auto-format des fichiers changés
qlty smells --all                # duplication, fonctions trop longues, complexité
qlty metrics --all --sort complexity --limit 10

# Activer un nouveau plugin (ex. ruff, eslint, golangci-lint)
qlty plugins list
qlty plugins enable ruff         # met à jour .qlty/qlty.toml automatiquement
```

Côté CI : le workflow `.github/workflows/qlty.yml` lance `qlty check` sur
chaque PR. La couverture est gérée par `qlty-coverage.yml` (squelette à
activer par projet — cf. commentaires dans le fichier et la
[documentation Qlty Coverage](https://docs.qlty.sh/coverage)).

> 💡 **Qlty Cloud** ([qlty.sh/gh/silamir](https://qlty.sh/gh/silamir)) ajoute
> commentaires de PR, gates de couverture, dashboard de maintenabilité.
> Installation : connecter la GitHub App au repo, aucun secret à gérer
> grâce à OIDC.

### Mettre à jour une dépendance

- **Automatique** : Dependabot ouvre des PRs hebdomadaires (`build:` ou
  `chore:`). Merger après review.
- **Runtimes (`mise.toml`)** : Dependabot ne supporte pas mise. Le workflow
  `mise-outdated.yml` tourne le 1er de chaque mois et tient à jour une issue
  « Runtimes mise.toml à mettre à jour », refermée automatiquement quand plus
  rien n'est en retard. Il n'ouvre pas de PR : un bump de `mise.toml` change
  aussi les versions locales des développeurs, donc ça mérite une décision.
  Forcer un relevé : `gh workflow run mise-outdated`.
- **Manuel** : adapter la version dans `mise.toml`, `package.json`,
  `pyproject.toml`, etc. selon le projet, puis ouvrir une PR
  `build(deps): bump X to Y`.

## Structure

```text
.
├── .editorconfig            # Conventions d'édition
├── .gitignore               # Fichiers ignorés (multi-langage)
├── .gitattributes           # Normalisation LF + binaires
├── .gitmessage              # Template de message Conventional Commits
├── docs/
│   └── OUTILS.md            # Inventaire de l'outillage : rôle, config, liens
├── scripts/
│   └── setup-git.sh         # Activation .gitmessage + alias + hooks
├── .gitleaks.toml           # Config Gitleaks (allowlist projet)
├── .pre-commit-config.yaml  # Hooks pre-commit
├── .markdownlint.json       # Règles markdownlint (pre-commit + Qlty)
├── .yamllint.yaml          # Règles yamllint (Qlty)
├── commitlint.config.cjs    # Règles Conventional Commits
├── LICENSE                  # Licence propriétaire Silamir
├── SECURITY.md              # Politique de remontée de vulnérabilités
├── CONTRIBUTING.md
├── CODE_OF_CONDUCT.md
├── CHANGELOG.md             # Keep a Changelog (FR), géré par release-please
├── AGENTS.md                # Instructions cross-vendor pour agents IA
├── CLAUDE.md                # Pointeur vers AGENTS.md (Claude Code)
├── mise.toml                # Pin versions Python / Node / Go / outils
├── .release-please-config.json    # Config release-please (sections FR, simple)
├── .release-please-manifest.json  # État de version (managé par release-please)
├── .qlty/
│   └── qlty.toml                  # Config Qlty (linters, smells, sources)
└── .github/
    ├── CODEOWNERS           # Reviewers auto-assignés par chemin
    ├── labels.yml           # Définition des labels standards
    ├── dependabot.yml
    ├── ISSUE_TEMPLATE/
    │   ├── bug_report.yml
    │   ├── feature_request.yml
    │   └── config.yml
    ├── PULL_REQUEST_TEMPLATE.md
    └── workflows/
        ├── ci.yml                # Pre-commit sur PR
        ├── gitleaks.yml          # Scan secrets (PR + cron hebdo)
        ├── scorecard.yml         # OpenSSF Scorecard (PR + cron hebdo)
        ├── dependency-review.yml # Bloque PR introduisant deps vulnérables
        ├── commitlint.yml        # Validation des messages de commit
        ├── pr-title.yml          # Validation du titre de PR
        ├── label-sync.yml        # Sync .github/labels.yml → labels du repo
        ├── qlty.yml              # Qlty check (linters multi-langages + smells)
        ├── qlty-coverage.yml     # Couverture de tests → Qlty Cloud (à activer)
        ├── mise-outdated.yml     # Veille des runtimes mise.toml (issue mensuelle)
        └── release-please.yml    # Release PR + tag + release notes auto
```

## Licence

Propriétaire — © 2026 Silamir. Voir [LICENSE](./LICENSE).
