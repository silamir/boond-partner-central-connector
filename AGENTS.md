# AGENTS.md

> Instructions destinées aux **agents de code** opérant dans ce dépôt :
> Claude Code, Cursor, Aider, OpenAI Codex, Continue, Goose, etc.
>
> Standard cross-vendor — voir <https://agents.md>.
> Source unique : ce fichier. `CLAUDE.md` redirige ici.

## À propos du projet

Projet Silamir issu du template [`silamir/template`](https://github.com/silamir/template).

- **Polyglotte** (pas de stack langage imposée — voir `mise.toml`)
- **Licence propriétaire Silamir** (cf. `LICENSE`)
- **Repos privés par défaut** dans l'organisation `silamir`

> ✏️ Adapter cette section à chaque clonage : nom du projet, description,
> stack effective, équipe responsable, lien Slack / Linear si pertinent.

## Bootstrap

Une seule commande après clonage :

```bash
./scripts/setup-git.sh
```

Cela installe :

- Le template de commit `.gitmessage`
- Les alias git (`git feat`, `git fix`, …) pour Conventional Commits
- Les hooks pre-commit + commit-msg

Versions des runtimes pinned dans `mise.toml` :

```bash
mise install   # installe Python, Node, et toute autre version listée
```

## Commandes utiles

| Commande | Effet |
|---|---|
| `pre-commit run --all-files` | Exécuter tous les hooks sur l'ensemble du repo |
| `gitleaks detect --redact --verbose` | Scan local des secrets |
| `qlty check` | Lint Qlty sur les fichiers changés |
| `qlty fmt` | Auto-format Qlty sur les fichiers changés |
| `qlty smells --all` | Détecter duplication, complexité, fonctions trop longues |
| `git feat auth "ajouter SSO"` | Commit `feat(auth): ajouter SSO` |
| `uv run python scripts/prepare_release.py` | Préparer la branche d'une release |
| `gh workflow run label-sync` | Re-synchroniser les labels du repo |
| `gh workflow run mise-outdated` | Relever les runtimes `mise.toml` en retard |

## Conventions de commit

**Obligatoire** : [Conventional Commits](https://www.conventionalcommits.org).
Validé par `commitlint` en pre-commit (`commit-msg`) **et** en CI.

- Format : `type(scope): sujet` (≤100 caractères).
- Types : `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`.
- `!` après le type pour signaler un BREAKING CHANGE (`feat(api)!: drop v1`).
- Sujet à l'impératif, en minuscule, sans point final.

Préférer les alias `git feat`, `git fix`, etc. installés par `setup-git.sh`.
Pour un message multi-ligne (corps + footer), `git commit` ouvre l'éditeur
avec le template `.gitmessage` préchargé.

## Sécurité — règles dures

1. **Aucun secret en clair.** Gitleaks scanne pre-commit + CI + cron hebdo.
   En cas de fuite accidentelle, considérer le secret comme compromis :
   le régénérer immédiatement et notifier `security@silamir.com`.
2. **Ne jamais bypasser les hooks** (`--no-verify`, `--no-gpg-sign`).
3. **Pas de dépendance GPL / AGPL** sans review légale préalable
   (`legal@silamir.com`). Code propriétaire, redistribué sous licence Silamir.
4. **Pas de push direct sur `main`** — toujours via Pull Request, jamais en
   force-push.
5. **Les actions GitHub sont épinglées par SHA**, avec la version en
   commentaire de fin de ligne. Ne jamais les remplacer par un tag : c'est
   Dependabot qui bumpe le SHA, et l'organisation peut activer la politique
   « require actions pinned to a full-length commit SHA », auquel cas un tag
   fait échouer le workflow.
6. **`persist-credentials: false` sur tout `actions/checkout`** qui n'a pas
   besoin de pousser, pour éviter que le token reste dans `.git/config`.
7. **Permissions en lecture seule au niveau du workflow** (`contents: read`
   ou `{}`) ; tout droit d'écriture se déclare sur le seul job qui en a besoin.
8. **Pas d'installation sans hash en CI** : pas de `pip install pkg==x.y`
   ni de `npm install pkg@x.y` dans un workflow. Passer par un lock
   (`uv sync --locked`, `npm ci`), que Dependabot tient à jour.

## Style de code

- `.editorconfig` est la source de vérité (indentation, encodage, EOL).
- Le reste est pris en charge par les hooks pre-commit (trailing whitespace,
  end-of-file-fixer, markdownlint, etc.) — laisser les hooks corriger.
- Pas de TODO sans ticket ou commentaire daté.

## CI / qualité

Workflows GitHub Actions exécutés sur chaque PR contre `main` :

- `ci.yml` — tous les hooks pre-commit
- `gitleaks.yml` — scan secrets sur l'historique complet
- `commitlint.yml` — validation des messages de commit
- `scorecard.yml` — score OpenSSF Scorecard
- `dependency-review.yml` — bloque les PRs qui ajoutent des deps avec CVE
- `codeql.yml` — analyse statique (SAST) du code Python et des workflows
- `fuzz.yml` — fuzzing Atheris du rapprochement d'entreprises (`fuzz/`)
- `qlty.yml` — Qlty check (linters multi-langages + smells + zizmor sur les workflows)
- `qlty-coverage.yml` — couverture de tests vers Qlty Cloud (squelette à activer par projet)

Et hors PR : `mise-outdated.yml` (veille des runtimes, cron mensuel).

> Une PR ne se merge pas avec une CI rouge.

## Qlty — qualité de code & couverture

[Qlty](https://qlty.sh) est l'outil unifié pour le lint, l'auto-format, la
détection de smells (duplication, complexité) et la publication de
couverture. Configuration dans [`.qlty/qlty.toml`](./.qlty/qlty.toml).

- Activer un plugin : `qlty plugins enable <plugin>` (ajoute l'entrée
  dans `qlty.toml`). Voir le catalogue : `qlty plugins list`.
- Quand on touche aux tests, lancer `qlty check` localement avant de
  pousser pour réduire l'aller-retour CI.
- Couverture : adapter `.github/workflows/qlty-coverage.yml` à la stack
  du projet (pytest --cov, jest --coverage, go test -coverprofile…) puis
  retirer la ligne `if: false`.
- Qlty Cloud (recommandé) : connecter le repo via la GitHub App de
  l'org `silamir` pour bénéficier des commentaires de PR et des gates
  de couverture sans secret à gérer (OIDC).

## Releases

L'organisation interdit aux GitHub Actions d'ouvrir des pull requests : le
workflow `release-please` ne peut pas créer la sienne. Une release se prépare
en local, depuis un `main` à jour :

```bash
uv run python scripts/prepare_release.py   # ou avec une version : … 1.0.0
```

Le script reprend la section « Non publié » de `CHANGELOG.md`, met la version à
jour partout et crée la branche `release/X.Y.Z` avec un commit. Une personne
ouvre la PR, puis, une fois celle-ci fusionnée, publie la release GitHub
(commandes affichées par le script). Cette release déclenche `publish.yml`, qui
publie le paquet sur PyPI par OIDC, sans jeton stocké.

## Don'ts

- ❌ `git commit --no-verify`
- ❌ Modifier `.github/workflows/`, `LICENSE`, `SECURITY.md` sans review CODEOWNERS
- ❌ Mélanger un reformatage massif et un changement fonctionnel dans le même commit
- ❌ Laisser des `console.log` / `print()` / `dbg!()` de debug
- ❌ Copier-coller du code externe sans vérifier sa licence
- ❌ Désactiver un hook pre-commit pour faire passer la CI (corriger le vrai problème)
- ❌ Remplacer un SHA d'action par un tag, ou élargir l'allowlist de `.gitleaks.toml`
  pour faire taire un finding (chaque chemin allowlisté est un angle mort)
- ❌ Stocker des secrets dans `mise.toml` (scanné par gitleaks)

## Où chercher

| Fichier | Pour quoi |
|---|---|
| `README.md` | Vue d'ensemble du projet |
| `docs/OUTILS.md` | Inventaire de l'outillage : rôle de chaque outil, sa config, sa doc |
| `CONTRIBUTING.md` | Workflow contributeur détaillé |
| `SECURITY.md` | Politique de remontée de vulnérabilités |
| `CHANGELOG.md` | Historique des releases ; écrire sous « Non publié » |
| `.github/CODEOWNERS` | Qui review quoi |
| `mise.toml` | Versions de runtimes |
| `.pre-commit-config.yaml` | Hooks actifs |
| `.markdownlint.json` | Règles markdownlint, partagées pre-commit + Qlty |
| `.yamllint.yaml` | Règles yamllint (alignées sur les conventions du repo) |
| `.gitleaks.toml` | Allowlist gitleaks |
| `commitlint.config.cjs` | Règles Conventional Commits |
| `.qlty/qlty.toml` | Config Qlty (plugins, smells, sources) |
