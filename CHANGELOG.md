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

## [0.9.0](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.9.0) - 2026-12-30

### Modifié

- Notes Boond lisibles sans connaître les codes d'AWS : segment, organisation
  commerciale, pays et canal de contact sont écrits en clair. Un code inconnu reste
  tel quel. La ligne « Géographie » devient « Zone AWS ». La table garde les codes :
  aucune note n'est reposée pour un libellé.

### Sécurité

- Un titre ou une description Boond qui contient un TJM, un tarif chiffré, une marge
  ou un prix d'achat ne part plus chez AWS : le brouillon ACE et le prospect sont
  bloqués, et le commercial sait quel champ corriger dans Boond.

## [0.8.0](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.8.0) - 2026-12-29

### Ajouté

- Pistes Boond → prospects Partner Central (`Settings.prospect_states`, vide par
  défaut) : une opportunité Boond « aws » encore à l'état de piste est reliée au
  prospect qu'AWS connaît déjà. Un rapprochement incertain est demandé dans Boond.
- Création automatique des prospects (`Settings.prospects_automatic`, désactivée
  par défaut, `Settings.prospects_per_run`) : sans validation humaine, avec une note
  Boond qui dit exactement ce qui a été envoyé. S'il manque une information, la note
  dit quoi corriger et rien n'est envoyé.
- Enrichissement AWS demandé une seule fois par prospect, puis noté sur
  l'opportunité Boond avec la prochaine étape conseillée. Une piste perdue propose
  de disqualifier le prospect.
- `ace_candidates` donne le prospect auquel une opportunité fait suite, et la note
  d'écriture ACE le cite (`report_in_boond(store=…)`).

### Modifié

- Avec `prospect_states`, une piste n'est plus proposée à la déclaration ACE : la
  carte des comptes la montre en « Lead AWS à traiter ». Son prospect n'est plus
  proposé à la reprise dans Boond.

## [0.7.2](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.7.2) - 2026-12-29

### Corrigé

- Mappage automatique : une seconde entre deux écritures. Partner Central n'accepte
  que deux créations par seconde : un run s'arrêtait après une dizaine de comptes.

## [0.7.1](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.7.1) - 2026-12-29

### Corrigé

- Mappage automatique : chaque compte client est lu en entier avant d'être comparé
  à Boond. La recherche de Partner Central ne donne que le nom : le site web et le
  pays semblaient manquer partout, ce qui préparait des mises à jour inutiles qui
  effaçaient la ville, et cachait les doublons reconnaissables à leur site web.
- Mise à jour d'un compte client : l'adresse est gardée si le pays ne change pas.

## [0.7.0](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.7.0) - 2026-12-29

### Ajouté

- Mappage automatique des comptes clients (`Settings.push_automatic`,
  `account_sync`) : chaque run crée les comptes clients manquants et reporte les
  changements de nom, de site web et de pays faits dans Boond, sans validation
  humaine, avec un compte rendu dans Boond. Désactivé par défaut. Les doublons
  probables sont retenus et rien n'est supprimé.
- `account_plan.plan_accounts` : ce que ce mappage ferait, sans rien écrire.
- Carte des comptes : liste des comptes clients à vérifier (doublons, inconnus
  d'AWS, valeurs différentes, hors périmètre, refusés), avec l'action attendue.
- `summarize_customers` : la note d'enrichissement devient le résumé de ce qu'AWS
  sait du client, avec ses opportunités, ses prospects et la prochaine étape
  (`account_map.cosell_by_company`).

### Modifié

- Un client inconnu d'AWS n'a plus de note dans Boond, et une société n'en a
  qu'une, même avec plusieurs comptes clients.

## [0.6.1](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.6.1) - 2026-12-29

### Corrigé

- Une opportunité ACE rejetée par AWS garde une étape ouverte (« Prospect ») :
  sans lien avec Boond, elle n'apparaît plus dans la carte des comptes ni parmi
  les opportunités dormantes. Liée à Boond, elle reste suivie.

## [0.6.0](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.6.0) - 2026-12-28

### Ajouté

- `Settings.texts` : nom de l'agent, noms des flags Boond et textes des actions
  Boond, avec les valeurs actuelles par défaut. À passer aussi à
  `BoondReviewQueue` et à `partner_central_agent`. Un gabarit qui demande un
  champ inconnu est refusé à la construction des réglages.
- Guide « Deploy it for your own company » (`docs/deploy.md`) et modèle
  CloudFormation minimal (`examples/infrastructure.json`).
- Publication du paquet sur PyPI à chaque release GitHub, sans jeton stocké
  (« trusted publishing »).

### Supprimé

- Constantes `TITLES`, `MATCH_TITLES`, `INSTRUCTIONS`, `CONFIRM_INSTRUCTIONS`,
  `FLAG_NAMES` et `NOTE_TYPE` de `review_queue`, `BLOCKED` et `NOT_PREPARED` de
  `pipeline_write` : leurs textes sont dans `texts`.

### Corrigé

- Une première note d'enrichissement refusée par Boond est bien retentée au run
  suivant : l'annuler demandait `dynamodb:DeleteItem`, un droit que la
  documentation ne donne pas à l'agent.

## [0.5.0](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.5.0) - 2026-12-27

### Ajouté

- Périmètre facultatif des propositions (`Settings.scope`) : responsables, agences
  ou flag Boond. Une déclaration ACE, un rapprochement ou une correction de
  pipeline qui part d'une fiche hors périmètre est refusé, y compris si Claude
  le demande. Un identifiant inconnu de Boond est une erreur. Sans
  périmètre, rien ne change.
- Événement de journal `reminder.failed`, au niveau `ERROR`.

## [0.4.1](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.4.1) - 2026-12-27

### Modifié

- Lecture des comptes clients par pages de 100, au lieu de 20 par défaut : cinq
  fois moins d'appels pour la relecture complète que fait chaque synchro.

## [0.4.0](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.4.0) - 2026-12-26

### Ajouté

- Invitations AWS reçues et pas encore acceptées (`invitations`) : chacune est
  rapprochée d'une société Boond, et si possible d'une opportunité, puis
  signalée une seule fois dans Boond par une action d'information, avec sa date
  d'expiration. Outil `pending_invitations`, en lecture seule, et
  `PartnerCentralReader.list_pending_invitations` et `get_invitation`. Le
  connecteur n'accepte ni ne refuse aucune invitation.
- Écart de montant (`amount`) dans l'hygiène du pipeline : signalé quand le
  montant Boond et douze mois de dépense ACE diffèrent de plus de
  `Settings.amount_ratio` fois (10 par défaut, 0 pour ne rien comparer). Rien
  n'est signalé si un montant manque ou n'est ni en euros ni en dollars.
- Historique des statuts de la carte des comptes (`account_history`) : la table
  garde le statut de chaque société et la date de son dernier changement. La
  carte et la synthèse donnent les changements des sept derniers jours.
- Responsables Boond de chaque compte (`Account.managers`, `Account.owner`),
  opportunités à déclarer (`AccountMap.to_declare`) et carte publiée aussi en
  JSON (`account-map/latest.json`).

### Modifié

- `review_pipeline` et `hygiene_tools` reçoivent les `Settings` au lieu de la
  seule correspondance des états.
- `account_report.publish` dépose quatre fichiers (Markdown et JSON).

## [0.3.0](https://github.com/silamir/boond-partner-central-connector/releases/tag/v0.3.0) - 2026-12-26

### Ajouté

- Comptes clients Partner Central (`customer_accounts`) : statut AWS
  (`ENRICHED`, `NO_MATCH_FOUND`, `ACTION_REQUIRED`…) et enrichissement (plan de
  compte, programmes éligibles, scores de solution et Marketplace, catégorie,
  profil). L'identifiant partenaire `BOOND-CSOC<id>` (`Settings.account_prefix`)
  relie un compte à sa société Boond sans rapprochement.
  `PartnerCentralReader.list_customer_accounts` et `get_customer_account`.
- Carte des comptes : statut « Compte AWS à activer » (prospect croisé), pour
  une société qu'AWS juge prometteuse sans co-sell en cours ; colonne des
  comptes clients et évolutions de l'enrichissement des sept derniers jours
  (`enrichment_updates`), que la synthèse du lundi résume.
- Enrichissement AWS noté dans Boond (`enrichment_tracking`,
  `enrichment_snapshots`) : une note datée sans flag sur la société au premier
  enrichissement d'un compte client, puis une note seulement quand une valeur
  suivie change ; de même pour les leads déjà écrits. Au plus
  `Settings.enrichment_notes_per_run` notes par run.
- Envoi par lot des sociétés Boond vers Partner Central, comme comptes clients
  (`account_batches`, `account_push`) : sociétés aux états de
  `Settings.push_company_states`, par lots de `Settings.push_batch_size`. Une
  validation dans Boond par lot, puis la confirmation de la liste exacte des
  comptes (validation n° 2), après laquelle le connecteur appelle lui-même
  `CreateCustomerAccount`, avec un jeton d'idempotence. Désactivé par défaut.
- Journal : `enrichment.noted`, `enrichment.failed` et `account_push.failed`,
  les deux derniers comptés par l'alarme d'erreurs.

### Modifié

- `build_account_map` lit aussi les comptes clients : le lecteur Partner
  Central doit fournir `list_customer_accounts`, et le rôle
  `SearchCustomerAccounts` (`docs/partner-central-policy.json`).
- `sync_decisions` applique la décision d'une action Boond à toutes les
  propositions qu'elle porte (un lot).
- `Confirmation` accepte une écriture directe : session Partner Central vide,
  sans appel d'outil (`Confirmation.direct`). `sync_confirmations` l'ignore.
- Garde-fou AGT-05 : `CreateCustomerAccount`, dans `account_push` seulement,
  est la seule écriture directe dans l'API Selling, et seulement après les deux
  validations.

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
