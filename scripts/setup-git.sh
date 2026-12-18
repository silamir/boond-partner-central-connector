#!/usr/bin/env bash
# scripts/setup-git.sh
#
# Configure git LOCALEMENT à ce dépôt pour faciliter l'écriture de
# messages Conventional Commits.
# - active .gitmessage comme template d'éditeur (git commit sans -m)
# - installe les alias git feat / fix / docs / chore / refactor / perf /
#   test / build / ci / style / revert
#
# Idempotent : peut être ré-exécuté sans danger.
# Effet limité au dépôt courant (git config --local).

set -euo pipefail

# Se positionner à la racine du repo, où qu'on soit appelé
REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

if [[ ! -f .gitmessage ]]; then
  echo "❌ .gitmessage introuvable à la racine du repo." >&2
  exit 1
fi

echo "→ Configuration de git (locale au repo $(basename "$REPO_ROOT"))"

# 1) Template de commit
git config --local commit.template .gitmessage
echo "  ✓ commit.template = .gitmessage"

# 2) Alias par type Conventional Commits
#    Usage :
#      git feat "ajouter le login SSO"          → feat: ajouter le login SSO
#      git feat auth "ajouter le login SSO"     → feat(auth): ajouter le login SSO
TYPES=(feat fix docs style refactor perf test build ci chore revert)
for t in "${TYPES[@]}"; do
  git config --local "alias.$t" \
    "!f() { if [ \$# -ge 2 ]; then git commit -m \"$t(\$1): \$2\"; else git commit -m \"$t: \$1\"; fi; }; f"
done
echo "  ✓ alias git installés : ${TYPES[*]}"

# 3) Hooks pre-commit (rappel)
if command -v pre-commit >/dev/null 2>&1; then
  if [[ ! -f .git/hooks/pre-commit ]] || [[ ! -f .git/hooks/commit-msg ]]; then
    echo "→ Installation des hooks pre-commit"
    pre-commit install
    pre-commit install --hook-type commit-msg
    echo "  ✓ hooks pre-commit + commit-msg installés"
  else
    echo "  ✓ hooks pre-commit déjà installés"
  fi
else
  echo "  ⚠️  pre-commit non détecté — installer avec : pipx install pre-commit"
fi

cat <<'EOF'

────────────────────────────────────────────────────────────────────────
Setup terminé. Exemples d'utilisation :

  git feat "ajouter le login SSO"
    → commit : "feat: ajouter le login SSO"

  git feat auth "ajouter le login SSO"
    → commit : "feat(auth): ajouter le login SSO"

  git fix api "corriger la pagination"
    → commit : "fix(api): corriger la pagination"

  git commit
    → ouvre l'éditeur avec le template .gitmessage pour messages détaillés
      (corps + footer + BREAKING CHANGE).

Note : les alias sont LOCAUX à ce dépôt — ils ne masquent rien dans tes
autres projets. Pour un effet global, copier les lignes [alias] depuis
.git/config vers ~/.gitconfig.
────────────────────────────────────────────────────────────────────────
EOF
