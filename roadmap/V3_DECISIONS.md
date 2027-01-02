# XCore V3 — Décisions, phases et critères de sortie

> **État au 24/12/2026 — conception, plus l'enveloppe de référence.** Aucun code natif n'existe dans le dépôt. Une seule pièce de V3 est écrite : l'enveloppe logique d'ADR-005 a son implémentation Python de référence (`xcore/kernel/protocol/envelope.py`) et son corpus commun (`tests/fixtures/envelope/`). Elle n'est **pas branchée** : aucun message ne circule encore sous cette forme, et le format du canal sandbox est inchangé. Une décision notée « Arrêté » est une **exigence de conception, pas une preuve d'implémentation**. Les valeurs numériques de ce document sont des propositions à valider, sauf mention explicite du contraire.

Ce document est la **source unique** de tout ce qui a un statut dans V3 : décisions, écarts vs spécification, questions ouvertes, phases, critères de sortie, seuils de performance et outillage à mettre en place. La cible et le comportement attendu sont décrits dans [`V3_DESIGN.md`](V3_DESIGN.md) ; la spécification normative est [`V3_NATIVE_RUNTIME_SPEC.md`](V3_NATIVE_RUNTIME_SPEC.md).

## Légende des statuts

| Statut | Signification |
| :--- | :--- |
| **Arrêté** | Choix fixé par la spécification (MUST / cible explicite), ou décision du projet consignée et datée dans son ADR. |
| **Proposition** | Position recommandée par les notes de conception, non figée. |
| **Ouvert** | Options à comparer et à trancher ; aucune valeur par défaut adoptée. |
| **Reporté** | Hors du jalon courant, à réévaluer après la phase indiquée. |

---

## Écarts assumés vs spécification normative

Le [README de la roadmap](ROADMAP_PROGRESS.md) pose la règle : en cas de divergence, la spécification est la source de l'intention et **tout écart doit être résolu explicitement**. Les trois écarts connus à ce jour :

| # | Spécification | Notes de conception | Statut |
| :--- | :--- | :--- | :--- |
| **E1** | §15 nomme les champs `message_type`, `destination` et inclut `flags` | L'enveloppe de [`V3_DESIGN.md` §3.3](V3_DESIGN.md#33-enveloppe-logique-versionnée) utilise `kind` et `target`, ajoute `deadline_unix_ms`, et ne reprend pas `flags` | **Clos le 24/12/2026** — spécification §15 amendée, voir ADR-005 |
| **E2** | §33 représente la version de protocole comme « protocol: 3.x » (majeur.mineur, visuellement lié à la version XCore) | `protocol_version: 1`, entier, explicitement indépendant des versions XCore/plugin/runtime | **Ouvert** — voir ADR-025 |
| **E3** | La spécification ne mentionne nulle part les wheels, `manylinux` ou l'ABI stable | La matrice de packaging est une **addition des notes de conception**, hors spécification | **Assumé** — voir ADR-022 |

E1 est clos : la spécification §15 a été amendée sur l'enveloppe des notes de conception (ADR-005). E2 doit être clos **avant la Phase 3**, par alignement sur la spécification ou par amendement de la spécification. Tant qu'il est ouvert, le format de version ne peut pas être présenté comme arrêté — `protocol_version: 1` reste un entier provisoire.

---

## Registre des décisions

| ADR | Titre | Statut | À trancher avant |
| :--- | :--- | :--- | :--- |
| [001](#adr-001--python-comme-plan-de-contrôle) | Python comme plan de contrôle | Arrêté | — (spec) |
| [002](#adr-002--rust-comme-plan-dexécution) | Rust comme plan d'exécution | Arrêté | — (spec) |
| [003](#adr-003--façade-pyo3-étroite-et-fallback-python) | Façade PyO3 étroite et fallback Python | Arrêté | — (spec) |
| [004](#adr-004--migration-incrémentale-en-sept-phases) | Migration incrémentale en sept phases | Arrêté | — (spec) |
| [005](#adr-005--enveloppe-logique-versionnée) | Enveloppe logique versionnée | Arrêté (24/12/2026) | — (clos) |
| [006](#adr-006--codec-et-transport-filaire) | Codec et transport filaire | Ouvert | Phase 3 |
| [007](#adr-007--identité-et-authentification-des-nœuds) | Identité et authentification des nœuds | Ouvert — racine asymétrique arrêtée (02/01/2027) | Phase 3 |
| [008](#adr-008--protection-contre-le-rejeu) | Protection contre le rejeu | Ouvert | Phase 3 |
| [009](#adr-009--négociation-de-version-du-protocole) | Négociation de version du protocole | Proposition | Phase 3 |
| [010](#adr-010--fédération-statique-puis-découverte-dynamique) | Fédération statique puis découverte dynamique | Arrêté / Ouvert | Phase 4 |
| [011](#adr-011--routage-et-sélection-de-nœud) | Routage et sélection de nœud | Proposition | Phase 4 |
| [012](#adr-012--propagation-et-validation-du-tenant) | Propagation et validation du tenant | Arrêté / Ouvert | Phase 3–5 |
| [013](#adr-013--sémantique-de-livraison-xbus) | Sémantique de livraison XBus | Arrêté / Ouvert | Phase 5 |
| [014](#adr-014--idempotence-et-clé-de-retry) | Idempotence et clé de retry | Ouvert | Phase 2/6 |
| [015](#adr-015--politique-de-retry) | Politique de retry | Ouvert | Phase 6 |
| [016](#adr-016--circuit-breaker) | Circuit breaker | Ouvert | Phase 6 |
| [017](#adr-017--failover) | Failover | Proposition | Phase 6 |
| [018](#adr-018--backpressure-et-files-bornées) | Backpressure et files bornées | Arrêté / Ouvert | Phase 6 |
| [019](#adr-019--observabilité-et-cardinalité-tenant) | Observabilité et cardinalité tenant | Ouvert | Phase 7 |
| [020](#adr-020--arrêt-gracieux-et-délais-de-drainage) | Arrêt gracieux et délais de drainage | Arrêté / Ouvert | Phase 3/7 |
| [021](#adr-021--surface-de-configuration-et-activation-du-chemin-natif) | Surface de configuration et activation du chemin natif | Arrêté (24/12/2026) | — (clos ; clés de cluster : ADR-010/027) |
| [022](#adr-022--matrice-de-packaging-des-wheels) | Matrice de packaging des wheels | Reporté | Phase 7 |
| [023](#adr-023--seuils-de-promotion-performance) | Seuils de promotion performance | Proposition | Phase 2 |
| [024](#adr-024--isolation-de-panne) | Isolation de panne | Arrêté | — (spec) |
| [025](#adr-025--format-de-la-version-de-protocole) | Format de la version de protocole | Ouvert | Phase 3 |
| [026](#adr-026--services-noyau-du-kernel-en-multi-nœuds) | Services noyau du kernel en multi-nœuds | Ouvert | Phase 4 |
| [027](#adr-027--placement-et-déclaration-des-plugins-par-nœud) | Placement et déclaration des plugins par nœud | Ouvert | Phase 4 |
| [030](#adr-030--détection-de-compromission-dun-nœud) | Détection de compromission d'un nœud | Ouvert | Phase 3 / 4 / 7 |

### ADR-001 — Python comme plan de contrôle

- **Contexte** : plugins, SDK, FastAPI, configuration, permissions, tenancy, schémas et orchestration sont déjà Python ; les réécrire serait une rupture d'API.
- **Décision (Arrêté)** : Python définit *quoi* exécuter et reste la surface programmable. Rust ne prend en charge ni la logique métier ni les plugins. (spec §1–§4, §26–§27)
- **Conséquences** : compatibilité des plugins préservée ; la frontière native doit rester petite.

### ADR-002 — Rust comme plan d'exécution

- **Contexte** : le plan distribué doit fournir concurrence sans GIL, latence prévisible, mémoire bornée et sûreté de transport.
- **Décision (Arrêté)** : IPC local/distant, transport, routage, membership, événements distribués et résilience sont implémentés dans `xcore-runtime` (Rust). (spec §5–§6)
- **Conséquences** : outillage Cargo/maturin et discipline `unsafe` ; les gains restent à mesurer (ADR-023).

### ADR-003 — Façade PyO3 étroite et fallback Python

- **Contexte** : l'extension native est optionnelle pendant la migration ; les plugins ne doivent pas dépendre d'un binaire.
- **Décision (Arrêté)** : Rust est caché derrière un adaptateur Python ; aucune structure Rust ni handle réseau n'est exposé. L'absence du module choisit explicitement le chemin Python de référence. (spec §27, §36)
- **Conséquences** : `import xcore` et `poetry build` doivent rester indépendants de l'extension ; la sélection du chemin actif doit être observable et testable (ADR-021).

### ADR-004 — Migration incrémentale en sept phases

- **Contexte** : livrer d'un coup transport, fédération et résilience rendrait la validation impossible.
- **Décision (Arrêté)** : Native Core → IPC local → transport → fédération → événements distribués → résilience → durcissement production. (spec §35)
- **Conséquences** : chaque phase a sa preuve de sortie ; la fenêtre de maintenance V2 court jusqu'au 31/12/2026 avant la Phase 1.

### ADR-005 — Enveloppe logique versionnée

- **Contexte** : Python et Rust doivent échanger la même structure avant même qu'un codec filaire existe.
- **Décision (Arrêté le 24/12/2026)** : champs `protocol_version`, `kind`, `request_id`, `source`, `target`, `deadline_unix_ms`, `tenant_id`, `trace_context`, `payload` — et `error` (`code`, `message`) pour un message d'erreur. L'écart E1 est résolu **par amendement de la spécification §15** (spec §8, §15) :
  - `message_type` devient `kind`, `destination` devient `target` (aligné sur l'argument `target=` de `ctx.ipc.call`).
  - `deadline_unix_ms` est ajouté : c'est le `timeout` de §8, porté comme échéance absolue. `0` ou absent : pas d'échéance.
  - `flags` est retiré : aucun usage concret n'est identifié, et un champ sans sémantique définie n'entre pas dans une enveloppe versionnée. **Ce que ce retrait engage** : un membre inconnu est ignoré, donc tout ajout qu'un destinataire DOIT comprendre passe par une nouvelle `protocol_version`. Si un marqueur devient nécessaire (compression, priorité, idempotence — ADR-014), il entrera comme champ nommé, avec sa sémantique, dans une nouvelle version.
- **Genres** : `request`, `response`, `error`, `cancel`. `event` viendra avec la Phase 5 (ADR-013), dans une nouvelle version. Un champ qui n'appartient pas au genre du message est ignoré.
- **Limites retenues, couvertes par le corpus** : 512 KiB pour l'enveloppe sérialisée (alignée sur la limite d'un message du canal sandbox), 64 niveaux d'imbrication (l'enveloppe est le niveau 1), noms de 1 à 128 caractères sans caractère de contrôle, `request_id` de 1 à 64 caractères parmi `[A-Za-z0-9._:-]`, `deadline_unix_ms` ≤ 2^53 − 1. Elles pourront devenir configurables après mesure.
- **JSON strict** — un message que deux analyseurs pourraient lire différemment est refusé :
  - partout : UTF-8 invalide, `NaN`/`Infinity`, demi-couple d'échappement `\uD800`–`\uDFFF`, dépassement de taille ou de profondeur ;
  - un nom de membre en double est refusé dans l'enveloppe et ses objets d'en-tête (`source`, `target`, `trace_context`, `error`) : un routeur et un destinataire ne doivent jamais y lire deux `tenant_id` différents ;
  - dans `payload`, que le runtime n'interprète pas, la dernière occurrence d'un nom l'emporte et les nombres ne sont vérifiés que dans leur syntaxe. C'est ce qui permet à une implémentation de transporter `payload` sans le reconstruire.
- **Référence et corpus** : `xcore/kernel/protocol/envelope.py` est l'implémentation Python de référence ; `tests/fixtures/envelope/corpus.json` — 283 cas de décodage (73 acceptés, 210 refusés), 24 d'encodage, 7 d'échéance au 24/12/2026 — est le corpus commun que le codec Rust devra reproduire cas pour cas (critère d'acceptation du MVP). **Une règle change dans le corpus d'abord.** Le format du corpus est décrit dans `tests/fixtures/envelope/README.md`.
- **Coût mesuré du codec de référence** (24/12/2026, CPU sur un cœur, variantes alternées, machine de développement chargée : seuls les rapports comptent), face au format actuel d'un message du canal sandbox (`json.dumps` / décodage sans contrôle) : **×3 à l'encodage et ×5 au décodage** d'un petit message (≈ 300 octets), ×1,6 à 1 Kio, ×1,2 à ×1,4 pour une charge utile structurée de 16 Kio à 256 Kio. La rigueur se paie en Python : un appel par objet de l'en-tête pour les doublons, puis la validation champ par champ. Un prototype de chemin « forme canonique » (une expression régulière sur l'en-tête que le codec émet lui-même) ramène l'aller-retour d'un petit message de ×3,6 à ×2,1 ; il n'est pas dans le dépôt. **Conséquence** : brancher ce codec tel quel ralentirait le canal sandbox de la V2. Le branchement devra venir avec ce chemin canonique ou avec le codec natif, et ces rapports sont la référence que le codec Rust doit battre (ADR-023).
- **Non spécifié en version 1** (hors corpus, à trancher si un cas réel se présente) : `-0` pour un entier de l'en-tête ; un nombre écrit sur plus de 1 000 caractères.
- **À régler avant la Phase 3** : `deadline_unix_ms` est une date absolue. Elle est exacte en local, où les deux bouts lisent la même horloge ; entre nœuds elle suppose des horloges synchronisées. À trancher avec ADR-009 : mesurer l'écart d'horloge à la poignée de main et refuser au-delà d'une tolérance, ou porter un budget de temps restant, réancré à chaque saut.
- **Conséquences** : l'enveloppe n'est pas le protocole réseau ; le codec final reste ouvert (ADR-006) et son format de version aussi (ADR-025, écart E2). Elle n'est **pas encore branchée** sur le canal sandbox : le brancher change le format du fil et son coût, c'est un incrément à part, mesuré avant/après.

### ADR-006 — Codec et transport filaire

- **Contexte** : la spécification fixe des exigences (binaire, faible allocation, évolution de schéma) sans choisir de format ni de bibliothèque.
- **Décision (Ouvert)** : comparer les candidats sur latence, allocation, taille, évolution de schéma et simplicité d'interop Python/Rust. Ne pas confondre ce choix avec l'enveloppe logique (ADR-005).
- **Options** : codec binaire à schéma vs format maison compact ; transport TCP vs QUIC vs autre. Aucune option retenue.
- **À trancher avant** : Phase 3, avec des benchmarks sur parcours équivalents.

### ADR-007 — Identité et authentification des nœuds

- **Contexte** : un nœud joignable n'est pas un nœud de confiance ; le précédent sandbox `ipc_id`/`ipc_token` est un modèle local, pas un protocole réseau.
- **Décision (Ouvert)** : exiger authentification mutuelle, autorisation, intégrité et validation de version. Mécanisme exact à arrêter, ainsi que la protection du transport et la gestion/rotation/révocation des secrets.
- **Amendement (Arrêté le 02/01/2027)** — **la racine d'authentification est asymétrique.** Aucun secret partagé ne sert de preuve d'identité ni de signature de code entre nœuds : *une clé de vérification partagée est aussi une clé de signature*, donc tout nœud capable de vérifier est capable de forger. Le dépôt en porte le cas — `sign_plugin`/`verify_plugin` calculent un HMAC-SHA256 sur `app.secret_key` (`xcore/kernel/security/signature.py`) et chaque nœud a besoin de ce secret pour vérifier : un seul nœud compromis signe alors du code que tous les autres acceptent (ADR-030).
  - **Ce que l'amendement engage** : la clé privée qui signe le **code** ne vit pas sur les nœuds ; la clé privée d'**identité** d'un nœud ne quitte pas ce nœud et n'est pas celle qui signe le code ; ce qu'un nœud porte pour vérifier ses pairs est **public**.
  - **Ce qu'il ne tranche pas** : le mécanisme exact, la protection du transport, et la gestion/rotation/révocation — tous restent ouverts pour la Phase 3. « Secrets provisionnés par nœud » reste recevable comme protection de *transport*, jamais comme racine d'authentification.
  - **Lien avec ADR-028** : le worker sandbox tourne sous le compte du kernel, donc une évasion lit ce que ce compte lit. *Où* vit la clé privée d'identité d'un nœud est autant une question d'ADR-028 que d'ADR-007.
- **Options** : certificats mutuels vs clés brutes Ed25519 avec enveloppe signée — les deux asymétriques.
- **À trancher avant** : Phase 3.

### ADR-008 — Protection contre le rejeu

- **Contexte** : un identifiant de corrélation seul n'empêche pas le renvoi d'une trame valide capturée.
- **Décision (Ouvert)** : définir fenêtre de détection, horodatage ou compteur, et politique de rejet avant d'exposer le transport.
- **À trancher avant** : Phase 3. Influence directe sur ADR-005 (champs d'enveloppe) et ADR-007.

### ADR-009 — Négociation de version du protocole

- **Contexte** : la version de protocole est indépendante des versions XCore et plugin.
- **Position (Proposition)** : négocier à l'établissement de la relation ; rejeter explicitement une version majeure incompatible, sans repli permissif.
- **À trancher avant** : Phase 3, conjointement avec ADR-025 (le format de version conditionne la règle de compatibilité).

### ADR-010 — Fédération statique puis découverte dynamique

- **Contexte** : il faut un premier jalon simple et déterministe pour valider le routage.
- **Décision (Arrêté pour le premier jalon)** : fédération statique via liste de nœuds (`cluster.id`, `nodes[]`). **Ouvert** : algorithme de découverte dynamique ultérieur, sans changer l'API IPC publique. (spec §12)
- **À trancher avant** : Phase 4 pour le premier jalon ; découverte reportée.

### ADR-011 — Routage et sélection de nœud

- **Contexte** : la cible peut être locale, sur un nœud éligible ou sur un nœud de repli ; le routage doit être déterministe.
- **Position (Proposition)** : vérifier simultanément existence, capacité, politique, tenant, échéance et état de résilience avant de sélectionner. (spec §8, §20)
- **Dépendance** : inutilisable sans ADR-027 — le routeur ne peut pas sélectionner un nœud tant que la *déclaration* du placement des plugins n'est pas définie.
- **À trancher avant** : Phase 4, puis ajusté en Phase 6 avec le circuit breaker.

### ADR-012 — Propagation et validation du tenant

- **Contexte** : l'isolation locale est acquise en V2 ; la propagation inter-nœuds ne l'est pas.
- **Décision (Arrêté)** : le tenant vérifié est une métadonnée de sécurité, transportée puis validée par le nœud destinataire **après** authentification de l'émetteur. Un `tenant_id` de payload ne prouve rien.
- **Ouvert** : format exact de la preuve de tenant, politique en mode tenancy désactivée, comportement sur incohérence. (spec §9, §25)
- **À trancher avant** : Phase 3 (transport) puis Phase 5 (événements).

### ADR-013 — Sémantique de livraison XBus

- **Contexte** : un bus distribué doit annoncer une sémantique explicite.
- **Décision (Arrêté)** : **au moins une livraison** ; les consommateurs tolèrent les doublons et utilisent `event_id`. L'exactement-une-fois n'est pas promis. (spec §18)
- **Ouvert** : stockage et rétention de déduplication, ordre des événements, comportement après redémarrage.
- **À trancher avant** : Phase 5.

### ADR-014 — Idempotence et clé de retry

- **Contexte** : rejouer un appel à effet de bord sans idempotence duplique l'effet.
- **Décision (Ouvert)** : définir quand une opération est idempotente, comment la clé est générée et transportée, comment le destinataire déduplique. **Aucun retry automatique dans le MVP.** (spec §15, §20)
- **À trancher avant** : Phase 2 pour le chemin local, Phase 6 pour le distribué.

### ADR-015 — Politique de retry

- **Contexte** : des retries non bornés sont une amplification de charge.
- **Décision (Ouvert)** : distinguer erreurs temporaires (reset, indisponibilité brève, timeout avant acceptation) et permanentes (validation, autorisation, métier, message mal formé). Les valeurs `max_attempts: 3`, backoff exponentiel et `max_delay: 2s` de la spécification sont **illustratives, pas adoptées**. (spec §21)
- **À trancher avant** : Phase 6.

### ADR-016 — Circuit breaker

- **Contexte** : chaque chemin distant doit avoir une machine à états `CLOSED / OPEN / HALF_OPEN`.
- **Décision (Ouvert)** : calibrer seuil de panne, temporisation de récupération et nombre de sondes en demi-ouverture. Les valeurs d'exemple de la spécification (`5`, `10s`, `1`) ne sont pas des engagements. (spec §19)
- **À trancher avant** : Phase 6, avec métriques et tests de charge.

### ADR-017 — Failover

- **Contexte** : un nœud défaillant doit être retiré du routage puis restauré après récupération.
- **Position (Proposition)** : séquence détection → arrêt du trafic → ouverture du circuit → nœud éligible → retry sûr → rétablissement. Ne jamais requalifier une erreur d'autorisation ou métier en erreur retryable. (spec §20)
- **À trancher avant** : Phase 6.

### ADR-018 — Backpressure et files bornées

- **Contexte** : aucune file non bornée n'est acceptable en V3.
- **Décision (Arrêté)** : files bornées et politique explicite parmi `reject`, `block`, `drop`, `shed`. **Ouvert** : capacités, délai d'attente, priorité et règles de shedding par type de message. (spec §22)
- **À trancher avant** : Phase 6 ; la documentation d'exploitation doit nommer les valeurs avant production.

### ADR-019 — Observabilité et cardinalité tenant

- **Contexte** : les attributs requis existent, mais exposer le tenant comme label de métrique peut faire exploser la cardinalité.
- **Décision (Ouvert)** : fixer conventions de nommage, cardinalité, confidentialité du tenant et politique de rétention avant d'activer ces attributs. (spec §24)
- **À trancher avant** : Phase 7.

### ADR-020 — Arrêt gracieux et délais de drainage

- **Contexte** : l'arrêt doit être déterministe même si un pair ou un plugin ne répond plus.
- **Décision (Arrêté)** : séquence cesser d'accepter → drainer requêtes → drainer événements → fermer connexions → quitter le cluster → arrêter le natif → arrêter Python. **Ouvert** : délais maximums, sort des messages restants, comportement en arrêt forcé. (spec §32)
- **À trancher avant** : Phase 3 (connexions) puis Phase 7 (politique complète).

### ADR-021 — Surface de configuration et activation du chemin natif

- **Contexte** : l'absence du module natif doit être un choix explicite de fallback, pas une erreur d'import. Au-delà de ce basculement, **aucune clé de configuration V3 n'est définie à ce jour** alors que la fédération statique (ADR-010) et le placement des plugins (ADR-027) en exigent.
- **Décision (Arrêté le 24/12/2026)** :
  1. **Mécanisme de bascule** : une seule clé, `runtime.native: auto | on | off` dans `integration.yaml`, défaut `auto`. Ordre de priorité : variable d'environnement `XCORE__RUNTIME__NATIVE` (le mécanisme de surcharge existant du loader), puis le YAML, puis le défaut.
     - `auto` : chemin natif si l'extension s'importe, sinon chemin Python, sans erreur.
     - `on` : chemin natif exigé. Son absence est une **erreur explicite au boot**, jamais un repli silencieux.
     - `off` : chemin Python, même si l'extension est installée.
     - Les booléens sont acceptés comme synonymes de `on` et `off` — YAML lit `on`/`off` non quotés comme des booléens. Toute autre valeur est une erreur de configuration, pas un retour au défaut.
  2. **Visibilité du chemin actif** : une ligne de log au boot (chemin retenu et raison) **et** une entrée de health check. Deux canaux, tous deux assertables en test.
  3. **Schéma des clés** : `runtime.native` est la seule clé V3 définie pour la Phase 1. Les clés de cluster (`cluster.id`, `cluster.nodes[]`) sont transférées à ADR-010 et ADR-027 (Phase 4), les limites de files et de buffers à ADR-018 (Phase 6).
- **Pas encore dans le code** : la clé sera ajoutée avec l'extension native (Phase 1B), pas avant. Une clé de configuration sans capacité derrière elle laisserait croire que le chemin natif existe.
- **Contrainte du dépôt** : tout champ ajouté à une dataclass de `xcore/configurations/sections.py` doit aussi être lu dans `loader.py`, sinon la clé YAML remonte en `unknown_config_keys`. Une clé V3 non câblée des deux côtés est un bug silencieux de configuration.

### ADR-022 — Matrice de packaging des wheels

- **Contexte** : la wheel native sera construite séparément et non publiée pendant la préparation.
- **Statut (Reporté)** : définir avant tout support annoncé les OS, architectures et versions de Python (ABI3 depuis 3.12), `manylinux`, macOS, Windows, et la procédure de smoke test d'import.
- **Écart assumé (E3)** : la spécification ne traite pas du packaging — cette exigence est une **addition des notes de conception**, et non une obligation de §33 (qui ne porte que sur la négociation de version de protocole).
- **À trancher avant** : Phase 7.

### ADR-023 — Seuils de promotion performance

- **Contexte** : une compilation réussie ne démontre aucun gain.
- **Position (Proposition)** : promouvoir l'IPC natif en Phase 2 si **p95 ≤ −20 %** *ou* **débit ≥ 1,25×**, sur au moins **5 exécutions comparables**, sans régression de compatibilité ni d'erreurs. (spec §29)
- **Conditions de comparabilité** (voir [§ Référence de performance](#référence-de-performance-et-protocole-de-mesure)) : même machine, même configuration, même payload, **même interpréteur Python et même construction (GIL ou free-threaded)**, zéro erreur, versions consignées.
- **Point à régler** : le critère « sans régression mémoire > 10 % » n'est pas mesurable avec l'outil actuel (`memory_delta_mb: 0.0` dans la baseline). Soit l'instrumentation mémoire est ajoutée au benchmark, soit le critère est retiré — il ne peut pas rester un seuil non mesurable.
- **À trancher avant** : Phase 2.

### ADR-024 — Isolation de panne

- **Contexte** : crash de plugin, de sandbox, de processus, de nœud, partition et surcharge sont normaux.
- **Décision (Arrêté)** : une panne isolée ne doit pas arrêter tout le cluster ; erreurs, délais, retries et transitions de membership restent traçables avec le contexte tenant. (spec §31)
- **Conséquences** : les mécanismes des ADR-016 à ADR-018 doivent être testés en chaos contrôlé avant production.

### ADR-025 — Format de la version de protocole

- **Contexte** : §33 de la spécification représente la version comme « protocol: 3.x », ce qui suggère un couple majeur/mineur indexé sur la version majeure de XCore. Les notes de conception et l'enveloppe utilisent un entier (`protocol_version: 1`) explicitement indépendant des versions XCore, plugin et runtime. Les deux ne peuvent pas coexister : « rejeter une version majeure inconnue » ne veut pas dire la même chose dans les deux modèles.
- **Décision (Ouvert)** — options :
  1. **Entier monotone** (`1`, `2`, …) : simple, aucune ambiguïté sur « majeur », mais aucun moyen d'exprimer une évolution compatible sans négociation de capacités séparée.
  2. **Couple majeur.mineur** (`1.0`, `1.1`) : majeur = incompatible et rejeté, mineur = additif et accepté ; plus expressif, demande une règle de compatibilité écrite et testée.
  3. Variante de (2) **désindexée de la version XCore** — pour éviter que « 3.x » laisse croire que protocole et framework évoluent ensemble, ce que la spécification interdit par ailleurs (§33 : les versions doivent rester séparées).
- **À trancher avant** : Phase 3, conjointement avec ADR-009. Clôt l'écart **E2** et impose, selon l'option retenue, un amendement de §33.

### ADR-026 — Services noyau du kernel en multi-nœuds

- **Contexte** : avec N nœuds exécutant chacun le kernel Python, plusieurs services noyau existants supposent aujourd'hui un seul processus ou leur propre mécanisme de coordination. Aucun document ne dit ce qu'ils deviennent en Phase 4. Questions concrètes :
  - **Scheduler** : le verrou distribué existe déjà (lock Redis ou bail en base, `scheduler/lease.py`). Coexiste-t-il avec le membership natif, ou le membership devient-il la source d'élection ? Deux mécanismes de leader concurrents sur le même job sont un risque de double exécution.
  - **Outbox** : les intentions sont enregistrées dans la transaction puis exécutées après commit. Quel nœud exécute, et que se passe-t-il s'il disparaît entre le commit et l'exécution ?
  - **KeyService** : clé par organisation (HKDF), versions et rotation. La rotation est-elle coordonnée entre nœuds, et comment un nœud détecte-t-il une version de clé plus récente ?
  - **Warm pool / plugins ephemeral** : pool par nœud (vraisemblable) ou notion globale ? Impact sur le routage d'un appel vers un plugin ephemeral distant.
  - **`PluginStateStore`** : l'état enable/disable persistant est-il partagé par le cluster ou local au nœud ? Un plugin désactivé sur un nœud et actif sur un autre doit être un état refusé ou explicitement supporté.
- **Décision (Ouvert)** : traiter chaque service séparément — « partagé par le cluster », « local au nœud » ou « coordonné par le membership » — et écrire le mode retenu, car il change le comportement observable.
- **À trancher avant** : Phase 4 (la question apparaît dès le deuxième nœud, pas en Phase 7).

### ADR-027 — Placement et déclaration des plugins par nœud

- **Contexte** : `NodeIdentity` porte un champ `capabilities` et le routeur (ADR-011) doit « vérifier la capacité de la cible », mais aucun document ne dit **comment un nœud sait quel plugin est hébergé où**, ni où cette information est déclarée. Sans cela, la Phase 4 n'a pas de critère de sortie vérifiable.
- **Décision (Ouvert)** — options :
  1. **Déduction depuis les plugins chargés** : chaque nœud annonce les plugins qu'il a effectivement chargés ; simple, mais le routage dépend d'un état de boot et un plugin mal déployé devient une cible manquante au runtime.
  2. **Déclaration dans la configuration du cluster** : la fédération statique (`nodes[]`) déclare les plugins attendus par nœud ; vérifiable au boot (écart configuration/réalité détectable), mais duplique une information déjà présente dans le déploiement.
  3. **Capacités nommées** : `plugin.yaml` déclare des capacités requises et la configuration du nœud déclare les capacités fournies ; plus souple pour le failover, plus de concepts à documenter.
- **À trancher avant** : Phase 4. Conditionne ADR-011 et la gestion de « cible inconnue » vs « cible connue mais aucun nœud éligible », qui ne sont pas la même erreur.

### ADR-030 — Détection de compromission d'un nœud

- **Contexte** : une question d'exploitation posée le 02/01/2027 — *avec la configuration actuelle, rien ne dit si un nœud est compromis*. Le constat de départ est plus dur que la question : **aucun schéma d'authentification ne peut le dire.** Un nœud compromis est, par définition, un nœud qui détient des credentials valides ; mTLS, Ed25519, DID ou registre de clés répondent tous à « détient-il la clé ? », et la réponse est oui. ADR-007 borne *qui entre* ; il ne dit rien de *ce qui tourne* sur un nœud déjà admis.
- **Ce que l'état actuel rend non seulement invisible, mais informulable** — les quatre points sont relevés dans le code au 02/01/2027 :
  1. **La signature de code est symétrique** : la clé qui vérifie est la clé qui signe (détail et conséquence dans l'amendement d'ADR-007). Un nœud compromis produit une signature valide pour du code arbitraire.
  2. **Le journal d'audit vit sur le suspect** : `_ipc_audit` (100 000 entrées — appelant, action, tenant, statut, code, durée) est en mémoire du nœud (`xcore/kernel/runtime/supervisor.py`). Un témoignage que l'accusé écrit et conserve ne vaut rien contre lui.
  3. **Rien ne déclare ce qu'un nœud est censé héberger** (ADR-027, ouvert) : toute demande de n'importe quel nœud est donc plausible, et il n'existe aucun comportement *déviant* à chercher. C'est le blocage de fond — l'absence de déclaration de placement rend la détection impossible **par construction**, pas par manque d'outillage.
  4. **Le chemin d'entrée le plus court est déjà ouvert** (ADR-028) : le worker sandbox tourne sous le compte du kernel, donc une évasion lit la configuration et les secrets. Le scénario le plus probable n'est pas un attaquant réseau, c'est un plugin.
- **Ce qui marche déjà et ne doit pas régresser** : `_verify_code` revérifie la signature à **chaque** chargement du code — reload d'un plugin *trusted* et chaque instance d'un plugin *ephemeral* comprises (`xcore/kernel/runtime/lifecycle.py`). La mécanique de re-vérification est la bonne ; seule la clé qu'elle emploie est à changer.
- **Décision (Ouvert)** — trois leviers, dans cet ordre de rapport valeur/coût, et un plafond :
  1. **Racine asymétrique** — tranchée par l'amendement d'ADR-007 (02/01/2027) : elle supprime la forge par un nœud compromis. Restent ouverts pour la Phase 3 : où vivent les clés, comment elles tournent, comment une révocation se propage et en combien de temps.
  2. **Moindre autorité déclarée** (ADR-027 + ADR-012) — un nœud déclare les plugins qu'il héberge et l'ensemble des tenants qu'il sert ; une requête hors de cet ensemble devient une **violation de protocole**, refusable et journalisable, et non un appel inhabituel. C'est ce qui transforme « je ne sais pas » en « j'ai une règle que la compromission doit enfreindre ». Sans cette déclaration, le levier suivant n'a rien à mesurer.
  3. **Observation par les pairs, exportée hors du nœud** — les seuls signaux qu'un nœud compromis ne peut pas blanchir sont ceux que les *autres* collectent : signature refusée, enveloppe refusée, tenant jamais servi qui apparaît, montée des refus de permission, appel hors capacités déclarées. À trancher : quels signaux, quel agrégat, où il est conservé, et à quelle cardinalité (ADR-019).
  4. **Plafond — attestation enracinée dans le matériel** (quote TPM, informatique confidentielle) : seul mécanisme où le rapport d'intégrité n'est pas écrit par le suspect lui-même. Dépend du déploiement, donc jamais une exigence d'installation ; même règle qu'ADR-021 — niveau explicite, visible au boot et dans un health check, jamais de repli silencieux. Reporté en Phase 7, avec ADR-028.
- **Ce que cette décision ne promettra pas** : un booléen « ce nœud est compromis ». Sans attestation matérielle, l'atteignable est de la **dérive détectée** et un **rayon d'explosion borné**. La réponse d'exploitation complémentaire est de **borner la fenêtre** — credentials à durée de vie courte et chemin de révocation rapide — plutôt que de prétendre fermer la porte. Toute page qui laisserait entendre l'inverse est à corriger : tant que la question est ouverte, c'est une limitation, jamais une garantie.
- **Écarté comme réponse à *cette* question — le registre de clés sur chaîne de blocs** (proposition du 01/01/2027) : il répond à « quelles clés sont autorisées », pas à « laquelle est aux mains d'un autre », et il a l'effet pervers de **ressembler** à une réponse. Trois coûts relevés : la révocation arrive à la finalité du bloc, quand un nœud compromis doit être exclu en millisecondes ; la clé qui écrit au registre devient le véritable credential d'administration, donc la confiance est déplacée et non supprimée ; et c'est une dépendance réseau de plus sur un chemin qui doit fonctionner **en partition**. Un appel de chaîne sur le chemin d'un appel distant est exclu par la barre de performance d'ADR-023 autant que par la disponibilité.
- **Retenu de la même proposition, sans chaîne — la partie W3C** : `did:key` n'est qu'une clé publique Ed25519 dans un encodage normalisé, et un *verifiable credential* à durée de vie courte est un candidat sérieux pour le format de preuve de tenant qu'ADR-012 laisse ouvert — vérifiable hors ligne, transportable dans un champ d'en-tête d'enveloppe. La **racine de confiance** (fichier statique d'ADR-010, registre HTTPS, journal de transparence, chaîne) doit rester une *interface* décidée en Phase 4, avec le fichier statique par défaut : la chaîne devient alors un choix de déploiement, jamais un engagement de protocole.
- **Ordre recommandé** : ADR-028 (confinement système) et racine asymétrique d'abord — ils ferment le chemin d'entrée le plus probable et la forge ; ADR-027/012 ensuite, pour rendre la déviation exprimable ; la racine de confiance en dernier, c'est la moins urgente des trois.
- **Preuve attendue** : un nœud qui charge du code non signé par la clé de release est refusé **par ses pairs**, pas seulement par lui-même ; une requête hors des capacités déclarées est refusée *et* visible depuis un autre nœud ; les deux rejoués en test d'intégration, pas seulement décrits.
- **À trancher avant** : Phase 3 (clés, rotation, révocation — avec ADR-007), Phase 4 (moindre autorité — avec ADR-027 et ADR-012), Phase 7 (attestation matérielle et agrégat d'observation — avec ADR-019 et ADR-028).

---

## Questions ouvertes par phase

| Phase | Questions à clore |
| :--- | :--- |
| **Phase 1 — Native Core** | Aucune : ADR-005 + écart **E1** et ADR-021 sont clos (24/12/2026) |
| **Phase 2 — IPC local** | ADR-014 (idempotence locale), ADR-023 (seuils de promotion, critère mémoire) |
| **Phase 3 — Transport** | ADR-006 (codec/transport), ADR-007 (identité), ADR-008 (rejeu), ADR-009 + ADR-025 + écart **E2** (version), ADR-012 (validation tenant), ADR-020 (connexions), horloge de l'échéance (ADR-005), ADR-030 (clés, rotation, révocation) |
| **Phase 4 — Fédération** | ADR-010 (découverte), ADR-011 (sélection de nœud), ADR-026 (services noyau multi-nœuds), ADR-027 (placement des plugins), ADR-030 (moindre autorité déclarée), clés de configuration du cluster (ex-ADR-021) |
| **Phase 5 — Événements** | ADR-012 (tenant sur événements), ADR-013 (rétention, ordre, redémarrage) |
| **Phase 6 — Résilience** | ADR-014 à ADR-018 (idempotence, retry, circuit, failover, backpressure) |
| **Phase 7 — Production** | ADR-019 (cardinalité), ADR-020 (drainage), ADR-022 (matrice wheels), ADR-030 (attestation matérielle, agrégat d'observation) |

Toute décision prise ici doit être répercutée dans [`V3_DESIGN.md`](V3_DESIGN.md) si elle change le comportement décrit, et dans la spécification si elle change la cible. **Tant qu'une question reste ouverte, la documentation la présente comme une limitation — jamais comme une garantie.**

---

## Phases et critères de sortie

### Migration incrémentale

| Phase | Portée (spec §35) | Preuve de sortie attendue |
| :--- | :--- | :--- |
| **1 — Native Core** | Runtime Rust, bindings Python, abstraction IPC native, sérialisation, infrastructure de benchmark | API plugin inchangée ; tests Rust/binding/corpus commun ; fallback Python ; build et install sans extension ; mesures reproductibles |
| **2 — Local IPC** | Déplacer les chemins IPC locaux à haute fréquence vers Rust | Comparaison natif/Python sur parcours identiques, compatibilité, fallback réactivable |
| **3 — Transport** | Gestionnaire de connexions, identité de nœud, transport, appels distants | Deux nœuds authentifiés échangent requêtes/réponses avec timeout, annulation, limites et version négociée |
| **4 — Fédération** | Registre de nœuds, fédération statique, routage, `FederatedHandler` | Routage déterministe vers handlers locaux/distants ; mauvais nœuds et contextes tenant incompatibles refusés |
| **5 — Événements distribués** | Transporter XBus entre nœuds en préservant l'API Python | Publication/consommation multi-nœuds ; sémantique de livraison, doublons, tenant et traces testés |
| **6 — Résilience** | Circuit breaker, retries, failover, backpressure, health monitoring | Machines d'état, surcharge et pannes transitoires testées ; aucune répétition d'effet de bord sans idempotence |
| **7 — Durcissement production** | Sécurité, benchmarks, chaos, observabilité, compatibilité protocole, tests de charge | Tous les critères de la Definition of Done sur une matrice de déploiement publiée |

**Pas de calendrier.** Les phases sont ordonnées et gatées, mais **aucune n'est estimée ni datée** au-delà du jalon connu : la fenêtre de maintenance V2 court jusqu'au 31/12/2026 et la Phase 1 commence après sa clôture. Toute date avancée pour les Phases 2 à 7 serait une invention.

### MVP — Phase 1 « Native Core »

**Intention** : livrer une frontière native compilable et testable, en conservant Python comme API et fallback de référence.

**Inclus**

1. Crate Rust `xcore-runtime` et extension PyO3 optionnelle ; API Python stable derrière un adaptateur interne.
2. Modèle d'enveloppe versionné, sérialisation JSON stricte, limites de taille et de profondeur, mapping déterministe des erreurs.
3. Abstraction IPC qui conserve l'interface d'appel Python actuelle et peut déléguer au chemin Python de référence.
4. Tests Rust, tests de binding/round-trip, tests de compatibilité de l'API, et test du fallback quand le binaire natif n'est pas installé.
5. Benchmarks reproductibles de sérialisation et d'appel local, comparés à la baseline Python enregistrée.

**Explicitement hors MVP**

- Connexion entre nœuds, découverte, fédération, routage distant, authentification de nœuds.
- XBus distribué, propagation réseau du tenant, circuit breaker, retries automatiques, failover, backpressure.
- Remplacement de tous les appels locaux par Rust (c'est la Phase 2).
- Suppression ou changement obligatoire du packaging Python existant.

**Critères d'acceptation**

- `poetry build` continue de produire le paquet Python sans Rust installé ; `import xcore` et les tests existants restent indépendants de l'extension.
- La CI exécute formatage, lint Rust, tests Cargo et build d'une wheel native ABI3 sur Linux/Python 3.12 ; la wheel reste un artefact séparé et non publié.
- Les versions Python 3.12, 3.13 et 3.14 gardent leur compatibilité ; le smoke test d'import de la wheel couvre au minimum Python 3.12 et un Python additionnel de la matrice avant toute publication.
- Pour tout cas du corpus JSON supporté, Rust et Python produisent un résultat équivalent ; les cas invalides sont rejetés explicitement et les limites appliquées avant toute allocation non bornée.
- Désactiver ou omettre l'extension sélectionne le fallback Python sans changement de l'API des plugins, et le chemin actif est observable (ADR-021).
- Les écarts **E1** et les questions d'ADR-005/ADR-021 sont clos. *(Fait le 24/12/2026.)*
- **Aucun gain de performance n'est revendiqué par le seul fait que le crate compile.**

**Séquence proposée**

| Incrément | Livrable | Sortie mesurable |
| :--- | :--- | :--- |
| Phase 1A | Types/enveloppes et codec Rust, adaptateur Python | Corpus commun, erreurs et limites validés ; fallback conservé |
| Phase 1B | Abstraction `NativeRuntime` et benchmarks | Tests de compatibilité, mesures Python/natif réplicables |
| Phase 2 | Migration ciblée de l'IPC local à haut débit | Comparaison avant/après réussie ; Python reste un fallback activable |

### Niveaux de validation requis

**Unitaires et contractuels** — Rust : codec/sérialisation, routeur, transport, circuit breaker, retry, membership, files. Python : bindings, API SDK, comportement des plugins, sélection explicite du fallback. Corpus commun Python/Rust : messages valides et invalides, versions, nombres limites, Unicode, tailles et profondeurs maximales, timeout, annulation, erreurs typées. Tests de limites : aucune allocation non bornée ; payload trop volumineux, version inconnue ou contexte invalide rejetés avant exécution du handler.

**Intégration** — vérifier successivement Python↔Rust, Python↔Nœud A, Nœud A↔Nœud B, puis Nœud A↔B↔C. Couvrir appels/réponses, événements, négociation de protocole, authentification, autorisation, propagation tenant et W3C, compatibilité de l'API plugin, démarrage sans extension native.

**Pannes et chaos contrôlé** — injecter crash de nœud, partition, timeout, reset de connexion, crash plugin, crash consommateur, file saturée. Vérifier l'isolation de la panne, les transitions health/membership/circuit, les délais de drainage, l'absence de fuite de tenant, le comportement des messages non acquittés. Reproductible et exécuté avant le statut production.

**Charge et performance** — mesurer IPC local, IPC distant, publication/consommation d'événements, sérialisation, routage, failover, circuit breaker, sur la matrice **10 / 100 / 1k / 10k** requêtes concurrentes. Pour chaque mesure, consigner matériel/OS, versions, payload, configuration, erreurs, p50/p95/p99, débit et mémoire ; ne comparer que des opérations fonctionnellement équivalentes.

### Definition of Done V3

V3 n'est complète que lorsque tous ces points sont **démontrés**, pas planifiés :

- [ ] Le runtime natif Rust existe et les bindings Python sont stables.
- [ ] L'IPC local peut utiliser le runtime natif et les appels distants fonctionnent.
- [ ] La fédération statique, le routage inter-nœuds et l'IPC cluster fonctionnent.
- [ ] XBus distribué fonctionne avec une sémantique de livraison explicite.
- [ ] Le contexte tenant est propagé et validé à travers les nœuds.
- [ ] Circuit breaker, failover et backpressure fonctionnent.
- [ ] Le tracing distribué conserve le contexte et fournit les attributs nécessaires.
- [ ] L'authentification des nœuds et le contrôle d'autorisation sont opérationnels.
- [ ] Les scénarios de panne ont une couverture d'intégration et les tests de chaos contrôlés passent.
- [ ] Des benchmarks reproductibles et des tests de charge sont établis et publiés.
- [ ] Les plugins Python existants restent compatibles via l'API publique et le fallback.
- [ ] Les versions de protocole, la matrice de plateformes et la procédure d'arrêt sont documentées et testées.
- [ ] Tous les écarts **E1–E3** et toutes les questions ouvertes de ce registre sont clos ou documentés comme limitations assumées.

**Critères de sortie sécurité** (sous-ensemble à vérifier avant de qualifier une capacité distribuée de prête) : authentification/autorisation de nœuds opérationnelles et testées ; tenant propagé et validé inter-nœuds ; limites de taille/profondeur/files appliquées et testées ; rejeu et incohérence de version rejetés ; scénarios de panne et chaos passés ; observabilité sans fuite de secrets et à cardinalité maîtrisée ; procédure d'arrêt et de drainage documentée et testée ; **aucun secret partagé comme racine d'authentification**, et le niveau de détection d'un nœud compromis écrit — comme limitation assumée ou comme garantie testée, jamais implicite (ADR-030).

Toute exception doit être présentée comme une limitation, jamais comme une case implicitement satisfaite. **Le statut de conception ou de Phase 1 ne vaut pas « V3 prête pour la production ».**

---

## Outillage à mettre en place (Phase 1)

Aucun de ces éléments n'existe aujourd'hui dans le dépôt — un scaffold de compilation Rust y a été introduit puis **retiré**, car il ne portait aucune capacité et laissait croire que la Phase 1 avait commencé. La Phase 1 devra mettre en place :

- un workspace Cargo racine avec le crate sous `native/xcore-runtime/` ;
- un `rust-toolchain.toml` épinglé — et une MSRV (`rust-version` du crate) soit alignée sur la toolchain épinglée, soit **vérifiée par un job CI dédié** : une MSRV annoncée mais jamais compilée n'a aucune valeur ;
- PyO3 avec ABI stable à partir de CPython 3.12 et un `pyproject.toml` Maturin **propre au crate**, exécuté depuis son répertoire pour ne pas hériter des métadonnées Poetry du projet racine ; la wheel native est versionnée séparément ;
- un `Cargo.lock` **committé** si la CI utilise `--locked` ;
- un job CI distinct des tests Python : `cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo test`, build maturin, puis import de la wheel ; sans publication de l'artefact natif ;
- les wheels multi-plateformes (`manylinux`, macOS, Windows) hors périmètre jusqu'à ADR-022.

Le packaging courant de `xcore` reste sous `poetry-core` : **aucun binaire natif ne doit être requis pour installer ou importer XCore**, à aucune phase.

---

## Référence de performance et protocole de mesure

### Baseline Python

Le benchmark `IPCBench.bench_real_ipc` mesure un appel réel séquentiel `Kernel → Caller → Receiver` entre plugins *trusted*, après un appel de chauffe. Ce n'est ni une mesure isolée de sérialisation ni une mesure réseau.

```bash
python scripts/benchmarks.py --suite ipc --calls 400 --output roadmap/performance-baseline-2026-12-09.json
```

| Date / échantillon | Parcours | Appels | Erreurs | Médiane | p95 | Débit | Environnement |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| 2026-12-09, 1 exécution indicative | Python *trusted*, `Kernel → Caller → Receiver` | 400 | 0 | 0,0625 ms | 0,1306 ms | 13 357 appels/s | Python 3.14.0 (construction standard, GIL actif), Linux, 8 CPU, 15,3 GiB RAM |

Rapport brut : [`performance-baseline-2026-12-09.json`](performance-baseline-2026-12-09.json). Les valeurs du tableau sont arrondies depuis ce rapport.

**Limites de cette baseline, à connaître avant de l'utiliser comme référence :**

- **Une seule exécution** : indicative uniquement. Aucune décision ne peut s'y appuyer seule.
- **Interpréteur 3.14.0 alors que la cible de build de la wheel est 3.12** : toute comparaison natif/Python doit fixer l'interpréteur, sinon l'écart mesuré mélange deux variables.
- **Pas de mesure mémoire exploitable** (`memory_delta_mb: 0.0`) : voir le point à régler dans ADR-023.
- Le rapport JSON duplique le bloc `results` (dans `meta` et à la racine) — artefact du sérialiseur de `scripts/benchmarks.py`, sans incidence sur les valeurs.

### Protocole de comparaison

Pour décider d'une promotion (ADR-023) : exécuter au moins **5 processus indépendants** sur la même machine, conserver tous les rapports, comparer les médianes des p95, avec le même payload, la même configuration, le **même interpréteur et la même construction Python**, zéro erreur et versions consignées. Séparer ensuite les mesures de sérialisation, d'appel local, de concurrence (1 / 10 / 100 / 1000) et de transport distant. **Ne comparer un résultat Rust qu'au parcours Python fonctionnellement équivalent**, avec taille de payload et charge précisées.

Une compilation réussie ou un benchmark isolé ne constitue pas un gain démontré.
