# Changelog

Toutes les modifications notables de ce projet sont documentées dans ce fichier.

Le format suit [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/) et ce
projet respecte [Semantic Versioning](https://semver.org/lang/fr/).

Les sections suivantes sont utilisées :

- **Ajouté** — pour les nouvelles fonctionnalités.
- **Modifié** — pour les changements de fonctionnalités existantes.
- **Déprécié** — pour les fonctionnalités à supprimer prochainement.
- **Supprimé** — pour les fonctionnalités retirées.
- **Corrigé** — pour les corrections de bugs.
- **Sécurité** — en cas de vulnérabilité.

## [Non publié]

## [0.2.0](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.2.0) - 2026-12-22

### Ajouté

- Correction de pipeline : une correction validée dans Boond (`pipeline_update`)
  est écrite dans ACE (`pipeline_write.request_pipeline_writes`). L'agent relit
  Boond et ACE et prend la correction dans Boond : rien n'est écrit si ACE est
  déjà à jour, la correction attend si AWS revoit l'opportunité, et un passage
  en « Closed Lost » ou une date de clôture passée ne sont pas demandés (une
  note dans Boond dit pourquoi). Sinon la mise à jour est demandée à l'agent
  Partner Central, puis confirmée dans Boond (validation n° 2), qui montre ce
  qu'elle change dans ACE.
- `request_confirmation(..., accept=...)` : une écriture préparée que le
  contrôle refuse est refusée aussitôt dans Partner Central, sans rien poser à
  confirmer (`write_not_as_asked`). Une correction de pipeline n'accepte
  qu'une mise à jour de son opportunité qui écrit une partie de la correction,
  et rien d'autre.

### Modifié

- `request_confirmation` et `render_writes` prennent `explain`, les lignes
  montrées avant les écritures, au lieu de `expected` : passer
  `gaps_with(expected)` pour les écarts avec un brouillon validé.
- `mark_written` garde le lien d'une paire déjà liée (création, auteur, score)
  au lieu de l'écraser.
- Le texte de l'action « ACE à confirmer » dit que la demande est refaite
  après 47 heures sans réponse.

### Corrigé

- Une confirmation (validation n° 2) restée sans réponse 47 heures, ou
  confirmée trop tard pour être transmise, est redemandée à Partner Central
  dans une nouvelle action « ACE à confirmer » (`confirmation.to_request`), au
  lieu de rester en erreur.

## [0.1.1](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.1.1) - 2026-12-21

### Corrigé

- Carte des comptes : un compte dont la déclaration ACE est validée, ou attend
  la confirmation de Partner Central, reste « Opportunité à déclarer » au lieu
  de sortir de la carte. Sa prochaine action suit la déclaration. La synchro,
  elle, ne la propose toujours pas une seconde fois.

## [0.1.0](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.1.0) - 2026-12-21

Première version publique.

### Ajouté

- Pont BoondManager ↔ AWS Partner Central : lecture des opportunités, leads et
  invitations ACE, client de l'agent Partner Central d'AWS (MCP), lecture et
  écriture Boond par le serveur MCP BoondManager, rapprochement des sociétés
  et des opportunités, brouillon d'opportunité ACE, écarts de pipeline, carte
  des comptes, double validation dans Boond et table DynamoDB des
  correspondances ([#4](https://github.com/silamir/boond-partner-central-connector/pull/4)).
- Agent d'exemple sur Claude (SDK Anthropic, Amazon Bedrock) : outils, prompt
  réglé par `Settings`, boucle d'appels
  ([#4](https://github.com/silamir/boond-partner-central-connector/pull/4)).
- Licence Apache-2.0 et fichier `NOTICE`
  ([#1](https://github.com/silamir/boond-partner-central-connector/pull/1)).
- Initialisation du projet à partir du template `silamir/template`.

### Documentation

- README en anglais : périmètre, installation depuis le tag, langues des
  textes ([#6](https://github.com/silamir/boond-partner-central-connector/pull/6)).
