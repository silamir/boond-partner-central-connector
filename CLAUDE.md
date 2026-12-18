# CLAUDE.md

Les instructions destinées aux agents IA (conventions du repo, commandes,
contraintes Silamir) sont consolidées dans **[AGENTS.md](./AGENTS.md)**,
qui suit le standard cross-vendor partagé avec Cursor, Aider, OpenAI Codex,
Continue, Goose, etc.

Claude Code charge ce fichier au démarrage. **Lire `AGENTS.md` en entier
avant toute modification du dépôt.**

---

> 💡 Pour éviter cette double lecture, remplacer ce fichier par un symlink :
>
> ```bash
> rm CLAUDE.md && ln -s AGENTS.md CLAUDE.md
> ```
>
> Claude Code suit le symlink. Compatible Mac/Linux, à éviter sur Windows
> (git matérialiserait le symlink en fichier texte contenant le chemin).
