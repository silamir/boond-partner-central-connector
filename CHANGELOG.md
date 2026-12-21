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
