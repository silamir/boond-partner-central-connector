# Contribuer

Merci de prendre le temps de contribuer ! Ce document décrit le workflow standard.

## Prérequis

- Git
- [pre-commit](https://pre-commit.com/) (`pipx install pre-commit` ou `brew install pre-commit`)
- Node.js (pour commitlint)
- [Qlty CLI](https://qlty.sh) (recommandé pour qualité + couverture) :
  `curl https://qlty.sh | sh` (macOS/Linux)

## Démarrage

```bash
git clone <repo-url>
cd <repo>
./scripts/setup-git.sh   # template de commit + alias + hooks pre-commit
```

Le script `setup-git.sh` est idempotent et installe :

- `.gitmessage` comme template (un `git commit` sans `-m` ouvre l'éditeur préchargé)
- Les alias `git feat`, `git fix`, `git docs`, `git refactor`, `git perf`, `git test`, `git build`, `git ci`, `git chore`, `git style`, `git revert` — **locaux au repo**
- Les hooks pre-commit (pre-commit + commit-msg)

Exemples d'alias :

```bash
git feat "ajouter le login SSO"              # → feat: ajouter le login SSO
git feat auth "ajouter le login SSO"         # → feat(auth): ajouter le login SSO
git fix api "corriger la pagination"         # → fix(api): corriger la pagination
```

## Workflow

1. **Crée une branche** depuis `main` :

   ```bash
   git checkout -b feat/ma-feature   # ou fix/, docs/, chore/...
   ```

2. **Code, teste, commit** avec un message [Conventional Commits](https://www.conventionalcommits.org/) :

   ```text
   feat(scope): description courte
   fix(scope): description courte
   ```

3. **Push** et ouvre une Pull Request vers `main`, avec un **titre au même
   format** que les commits (`fix(api): corriger la pagination`) : après un
   squash, c'est le titre qui devient le message du commit sur `main`.
4. Remplis le template de PR (lien vers l'issue, type de changement, checklist).
5. Attends que la CI soit verte. Au minimum :
   - Pre-commit OK
   - Gitleaks OK
   - Commitlint OK
   - Titre de PR OK (si le contrôle échoue, corrigez le titre : rien à repousser)
6. Demande une review.

## Règles

- **Jamais de secret en clair.** Si tu en pousses un par erreur, considère-le compromis : régénère-le immédiatement et préviens `security@silamir.com`.
- **Commits atomiques.** Un commit = un changement logique.
- **Pas de force-push sur `main`.** Force-push uniquement sur tes branches de feature, si nécessaire.
- **Doc à jour.** Si tu changes un comportement, mets à jour le README ou la doc concernée.

## Tester en local avant de pousser

```bash
pre-commit run --all-files

# Qualité de code (linters + smells multi-langages)
qlty check --all
qlty smells --all
```

Sur un projet avec tests, lancer aussi la suite avec couverture
(`pytest --cov`, `jest --coverage`, `go test -coverprofile`…) puis
vérifier la publication via `qlty coverage publish coverage/lcov.info`
(en dry-run : `qlty coverage publish --dry-run`).

## Avec GitHub Desktop

GitHub Desktop appelle `git` en interne, donc les hooks **fonctionnent** :

- ✅ **Pre-commit hooks** (gitleaks, trailing-whitespace, …) s'exécutent → si
  un secret est détecté, le commit échoue avec une popup d'erreur.
- ✅ **Hook commit-msg** (commitlint) valide le message → si le format n'est
  pas Conventional Commits, le commit est rejeté.
- ✅ **Fixers automatiques** (end-of-file-fixer, etc.) modifient les fichiers
  en place → GitHub Desktop affiche les changements ; il faut les re-stager
  et re-committer.

### Ce qui n'est pas exposé dans la GUI

- ❌ **`.gitmessage`** — le template n'est pas chargé dans le formulaire de
  commit. Il faut taper le format manuellement.
- ❌ **Les alias `git feat`, `git fix`…** — invisibles dans la GUI.

### Où taper quoi

GitHub Desktop a deux champs ; les mapper ainsi :

| Champ GitHub Desktop | Contenu | Exemple |
|---|---|---|
| **Summary** (≤72 chars) | `type(scope): sujet` | `feat(auth): ajouter le login SSO` |
| **Description** (optionnel) | Corps du message (pourquoi, refs) | `Closes #42` |

### Le piège du `PATH`

GitHub Desktop est lancé par Finder (macOS) ou l'Explorateur (Windows) et
n'hérite **pas** du `PATH` de ton shell. Si pre-commit appelle `gitleaks`,
`node`, ou `python` via un installateur custom (`pipx`, `mise`, `pyenv`),
ces binaires ne seront pas trouvés et le hook échouera avec un
`command not found` cryptique.

**Solutions :**

- **macOS** : installer pre-commit via `brew install pre-commit` (binaire
  dans `/opt/homebrew/bin`, déjà dans le PATH par défaut). Idem pour les
  outils pinned dans `mise.toml` — préférer `brew install gitleaks node`
  pour le client GUI.
- **macOS — alternative** : ajouter au `~/.zshenv` (chargé même par les apps
  GUI) :

  ```bash
  export PATH="$HOME/.local/bin:/opt/homebrew/bin:$HOME/.local/share/mise/shims:$PATH"
  ```

- **Windows** : installer pre-commit dans `%LocalAppData%\Programs\Python\...\Scripts`
  ou ajouter les chemins en variable d'environnement utilisateur (Panneau
  de configuration → Variables d'environnement).

### Backstop côté serveur

Même si un commit malformé passe en local (hooks contournés, PATH cassé,
etc.), GitHub rejette le push grâce à un **ruleset Conventional Commits**
côté serveur. La règle valide le message du commit final mergé sur `main`
contre le regex Conventional Commits. Un message non conforme provoque un
refus du merge.

## Reporter un bug ou demander une feature

Utilise les [templates d'issue](.github/ISSUE_TEMPLATE/).

Pour une vulnérabilité de sécurité, voir [SECURITY.md](./SECURITY.md).
