# XCore V3 — Conception : cible, invariants et compatibilité

> **État au 24/12/2026 — conception, plus l'enveloppe de référence.** Aucun code natif n'existe dans le dépôt : pas de crate Rust, pas de chaîne de compilation native, pas de transport cluster. Seule l'enveloppe du §3.3 a une implémentation Python de référence et un corpus commun, non branchés (voir ADR-005). La fenêtre de maintenance V2 court jusqu'au **31/12/2026** et l'implémentation de la Phase 1 est prévue après sa clôture. Rien dans ce document ne doit être lu comme une capacité livrée ou une garantie de production.

**Documents V3 — il n'y en a que trois :**

| Document | Rôle |
| :--- | :--- |
| [`V3_NATIVE_RUNTIME_SPEC.md`](V3_NATIVE_RUNTIME_SPEC.md) | Spécification normative (§1–§39). Source de l'intention de la cible. |
| **Ce document** | Déclinaison de la cible : pourquoi, architecture, sémantique distribuée, sécurité, menaces, compatibilité des plugins, vocabulaire. |
| [`V3_DECISIONS.md`](V3_DECISIONS.md) | Tout ce qui a un **statut** : registre ADR, écarts assumés vs spécification, questions ouvertes, phases, critères de sortie, référence de performance. |

Règle de non-duplication : **ce document décrit un comportement attendu, il ne décide rien.** Toute valeur, tout seuil, tout choix de mécanisme et tout « à trancher » vit dans [`V3_DECISIONS.md`](V3_DECISIONS.md) et nulle part ailleurs. Suivi d'avancement : [`ROADMAP_PROGRESS.md`](ROADMAP_PROGRESS.md) (EN) / [`executed_roadmap.md`](executed_roadmap.md) (FR).

---

## 1. Pourquoi V3, et pourquoi Rust

> En une phrase : **V2 optimise un processus unique ; V3 doit dépasser le processus unique sans abandonner Python comme surface programmable.** Rust est retenu pour la couche qui franchit cette limite — pas pour réécrire XCore.

### 1.1 Ce que V2 fait bien, et où il s'arrête

V2 est un runtime **mono-processus**, plugin-first : plugins *trusted* in-process (non sandboxés), plugins *sandboxed* en sous-processus relié par IPC JSON *newline-delimited* authentifié par message, plugins *ephemeral* servis depuis un warm pool, bus d'événements (`XBus`) et multi-tenancy **locaux**, OpenTelemetry réel avec propagation W3C de bout en bout (HTTP → plugin → IPC sandbox).

Ces choix sont corrects pour la portée de V2. Ils définissent aussi, mécaniquement, les plafonds que V3 doit lever :

| Limite structurelle de V2 | Conséquence concrète |
| :--- | :--- |
| Une seule instance de runtime | Pas de montée en charge horizontale, pas d'appel inter-nœuds, pas de fédération, pas de bascule en cas de perte de processus. |
| Interpréteur Python unique (GIL) | Le code *trusted* in-process partage un interpréteur : le travail CPU-bound ne s'exécute pas réellement en parallèle ; les sauts IPC à haut débit payent l'ordonnancement et la sérialisation Python. |
| IPC sandbox par pipes + JSON par ligne | Chaque saut traverse une frontière de processus, sérialise/désérialise et reste borné (512 KiB de réponse) ; latence et débit dépendent du chemin Python. |
| Bus d'événements local | Pas de publication/consommation entre nœuds, pas de sémantique de livraison distribuée. |
| Résilience locale | Pas de circuit breaker, failover, backpressure ni retries distribués au sens réseau. |
| Isolation tenant locale | Le tenant vérifié n'est pas encore propagé ni revalidé inter-nœuds. |

L'ordre de grandeur du coût actuel d'un saut IPC local est mesuré et publié : voir [`V3_DECISIONS.md` § Référence de performance](V3_DECISIONS.md#référence-de-performance-et-protocole-de-mesure).

### 1.2 L'objectif de V3

Étendre XCore d'un runtime de plugins mono-processus vers une **plateforme d'exécution distribuée** : montée en charge horizontale (ajouter des nœuds plutôt que grossir un processus), isolation de panne, communication inter-nœuds avec tenant/échéance/trace préservés, fédération statique puis routage et découverte, résilience de transport (circuit breaker, failover, retries bornés, backpressure, arrêt gracieux).

### 1.3 Pourquoi Rust pour le plan d'exécution

L'invariant qui structure tout V3 :

> **Python décide *quoi* exécuter ; Rust détermine *comment* l'appel ou l'événement est acheminé et exécuté.**

Arguments de conception — **pas** des gains mesurés :

| Exigence V3 | Propriété de Rust mobilisée |
| :--- | :--- |
| Concurrence réelle sans GIL | Threads/async natifs et vrai parallélisme pour le transport et les files ; la boucle asyncio Python n'est plus le goulot d'étranglement du plan d'exécution. |
| Latence prévisible | Absence de pauses de ramasse-miettes ; modèle *ownership/borrowing* ; contrôle fin de l'allocation. |
| Mémoire bornée | Files et buffers bornés par construction ; pas d'allocation non bornée sur entrée invalide (spec §22/§30). |
| Débit de sérialisation | Codec binaire, faible allocation, potentiel de lecture sans copie, plutôt que JSON par ligne. |
| Connexions réseau | I/O asynchrone, pooling, réutilisation de connexions, timeout, annulation, arrêt gracieux. |
| Sûreté mémoire | Sécurité mémoire *sans* gestion manuelle ; `unsafe` isolé, motivé, revu. |
| Isolation de panne | Le plan d'exécution natif peut survivre à un plugin ou un nœud défaillant sans entraîner tout le cluster. |
| Petite frontière stable | PyO3/maturin exposent une façade étroite ; les plugins ne voient jamais Rust ni les handles de transport. |

Rust n'est donc pas choisi « parce que c'est rapide » : il est choisi parce que **sécurité mémoire + latence prévisible + concurrence sans GIL + files bornées** sont exactement les propriétés qu'un plan d'exécution réseau et résilient doit garantir simultanément.

### 1.4 Pourquoi pas une autre option

| Option | Attrait | Pourquoi non retenue comme plan d'exécution V3 |
| :--- | :--- | :--- |
| **Rester 100 % Python/asyncio** | Simplicité, un seul langage, zéro outillage natif. | Concurrence limitée par le GIL pour le travail CPU, coût par saut, difficulté à tenir files/buffers bornés et un plan réseau à forte concurrence avec une latence prévisible. **Conservé comme fallback et référence de compatibilité.** |
| **Go** | Excellente concurrence, déploiement simple. | Ajoute un second runtime managé avec GC ; interop Python via cgo/FFI plus lourde. La cible privilégie le contrôle mémoire et l'absence de GC pour un plan embarqué via PyO3. |
| **C / C++** | Performance maximale, contrôle total. | Coût de sûreté mémoire et de maintenance plus élevé ; Rust offre une performance comparable avec des garanties de sûreté. |
| **Node / TypeScript** | Écosystème riche. | Runtime à GC, histoire « systèmes » plus faible pour un plan de transport natif embarqué. |

**L'argument n'est pas uniquement le GIL.** CPython propose depuis 3.13 une construction *free-threaded* (PEP 703), officiellement supportée à partir de 3.14 ; elle n'est pas utilisée par la référence de performance publiée, qui tourne sur une construction standard avec GIL (`sys._is_gil_enabled() → True`). Mais même sur une construction sans GIL, il resterait à construire ce que Rust apporte ici : codec binaire, gestion de connexions, files bornées, politique de backpressure, circuit breaker et frontière native stable. Le free-threading supprime une contrainte d'exécution ; il ne fournit pas un plan d'exécution distribué.

### 1.5 Ce que Rust ne fera *pas*

- **Pas de réécriture de XCore en Rust** : kernel, SDK, plugins, API FastAPI et logique métier restent Python.
- **Pas de nouveau langage de plugin** : `ctx.ipc.call(...)` et l'API événements restent identiques, où que soit la cible.
- **Pas une dépendance obligatoire** : `import xcore` et le packaging Python ne doivent jamais exiger le binaire natif ; son absence sélectionne le **fallback Python**.
- **Pas de gain revendiqué du seul fait de compiler** : aucun gain n'est annoncé tant qu'il n'est pas mesuré sur deux parcours fonctionnellement équivalents.

### 1.6 Coûts assumés

Outillage double (Cargo, maturin, chaîne Rust épinglée, job CI dédié) ; distribution binaire (wheels multi-plateformes, ABI stable `abi3` CPython 3.12+) ; maintenance bilingue (débogage à travers la frontière FFI, gestion explicite du GIL et des threads, interdiction d'invoquer un callback Python depuis un thread Rust) ; discipline `unsafe` ; risque de surpromesse ; montée en compétence Rust et analyse de performance reproductible. Ces coûts sont acceptés **parce que** la cible distribuée les rend rentables ; ils ne le seraient pas pour un simple gain de vitesse locale.

---

## 2. Architecture cible

V3 n'est pas une réécriture. Python reste la surface programmable et le plan de contrôle : plugins, SDK, API, logique métier, configuration, schémas, intégrations, chargement, permissions, orchestration. Le runtime natif Rust prend en charge les mécanismes d'exécution et de transport sensibles à la latence, à la concurrence ou aux pannes.

```mermaid
flowchart LR
    subgraph Python[Plan de contrôle Python]
        SDK[SDK et API plugin]
        Kernel[Kernel : cycle de vie, permissions, tenancy]
        App[API, orchestration et logique métier]
    end
    subgraph Rust[Plan d'exécution natif Rust]
        IPC[IPC et sérialisation]
        Router[Routage et fédération]
        Transport[Transport et connexions]
        Events[Événements et résilience]
    end
    SDK --> IPC
    Kernel --> IPC
    App --> SDK
    IPC --> Router --> Transport
    IPC --> Events
```

### 2.1 Responsabilités et frontières

| Composant | Responsabilité cible | Hors de sa responsabilité |
| :--- | :--- | :--- |
| Kernel Python | Plugins, cycle de vie, registre logique, permissions, tenant authentifié, configuration, orchestration | Découverte réseau, membership, retry bas niveau, état des circuits |
| SDK Python | Contrat public stable pour appels IPC, événements et cycle de vie | Exposer les structures Rust, handles réseau ou choix de localisation |
| Runtime Rust | IPC, sérialisation, transport, routage, membership, événements distribués, résilience | Logique métier, remplacement des plugins Python |
| Binding PyO3 | Façade native étroite derrière un adaptateur Python | API parallèle directement consommée par les plugins |

La frontière Python↔Rust doit rester petite. Les opérations potentiellement bloquantes ne doivent pas bloquer la boucle asyncio ni conserver le GIL pendant le travail Rust ; le propriétaire de la boucle et l'arrêt du runtime sont explicites. Aucun callback Python n'est invoqué depuis un thread Rust.

### 2.2 Modes d'exécution visés

1. **Embarqué** dans le processus Python XCore — cible initiale de l'intégration PyO3.
2. **Runtime autonome** auquel le processus Python parle par IPC — sépare les cycles de vie sans changer l'API plugin.
3. **Nœud de cluster** combinant runtime Python et runtime natif, relié aux autres nœuds.

### 2.3 Chemin logique d'un appel

```text
appel SDK → enveloppe logique → registre logique → emplacement du plugin
          → politique tenant/capacité → transport local ou distant → handler
```

Le contexte logique de requête comporte au minimum : identifiant de requête, caller, tenant authentifié (si tenancy active), cible/action, échéance, contexte de trace, métadonnées. **Le payload métier ne fait jamais autorité sur l'identité ni sur le tenant.**

L'API plugin reste indépendante de l'emplacement : `await ctx.ipc.call(target="inventory", action="reserve", payload=data)` doit rester identique lorsque le destinataire passe du même processus à un processus local, un sandbox, un autre nœud ou un autre cluster. Le choix du transport est interne au runtime.

### 2.4 Nœuds, fédération et routage

Un **nœud** est une instance du runtime — à ne pas confondre avec un *worker* de sandbox, qui est un sous-processus d'exécution de plugin et non un membre du cluster. L'identité logique d'un nœud comprend `node_id`, `cluster_id`, versions de runtime et de protocole, capacités, adresse, état/santé. Le membership suit des transitions explicites `JOINING → READY → DEGRADED → UNAVAILABLE → REMOVED` et ne dépend pas du code métier Python.

La première fédération visée est **statique**, configurée par une liste de nœuds ; une découverte dynamique pourra être ajoutée sans modifier l'API IPC publique. `FederatedHandler` masque l'emplacement physique et offre une interface cohérente vers un handler local, un processus local, un nœud distant ou un nœud de repli.

Le routage vérifie **simultanément** l'existence de la cible, sa capacité, la politique de routage, le tenant, l'échéance et l'état de résilience. Le failover ne doit jamais sélectionner une destination qui viole la portée tenant ou les autorisations du handler.

Le transport natif devra fournir I/O asynchrone, réutilisation et pooling de connexions, buffers bornés, délais, annulation, backpressure et arrêt gracieux. Le choix du transport, du codec filaire, du mécanisme d'identité et le placement des plugins sur les nœuds sont des décisions ouvertes — voir [`V3_DECISIONS.md`](V3_DECISIONS.md).

---

## 3. Frontière Python↔Rust et enveloppe logique

Deux choses à ne pas confondre : la **frontière d'extension dans un processus** (PyO3) et le **protocole réseau** futur. Un appel PyO3 n'est pas, à lui seul, un protocole de confiance inter-nœuds.

### 3.1 Principes

- Python garde l'API publique des plugins, l'orchestration et la compatibilité. Le module Rust reste privé derrière un adaptateur Python ; les plugins ne reçoivent ni objet Rust ni handle de transport.
- L'extension native est **optionnelle**. Absente ou désactivée, l'adaptateur sélectionne l'implémentation Python existante sans changement de signature observable.
- Les frontières d'échange n'acceptent que des valeurs JSON : `null`, booléens, chaînes UTF-8, nombres finis représentables en `i64`/`u64` ou `f64`, listes, objets à clés chaîne. Refuser NaN/Inf, clés non chaîne, objets Python arbitraires, entiers hors plage ; encoder explicitement les octets (par exemple en Base64).
- Aucun `pickle`, aucune exécution de code, aucune donnée d'identité secrète ne traverse la frontière. Le claim tenant vient du contexte authentifié du processus ; un `tenant_id` porté par un message n'est jamais une preuve d'identité.

### 3.2 Façade Python visée

```python
class NativeRuntime(Protocol):
    async def start(self) -> None: ...
    async def call_local(
        self,
        target: str,
        action: str,
        payload: Mapping[str, JsonValue],
        *,
        context: CallContext,
    ) -> JsonValue: ...
    async def close(self) -> None: ...
```

`CallContext` transporte un `request_id`, une échéance monotone, le tenant déjà vérifié et le contexte W3C (`traceparent`/`tracestate`) lorsqu'ils existent. La façade conserve les appels existants de type `await ctx.ipc.call(target=..., action=..., payload=...)` et remplit le contexte depuis le contexte d'exécution, **pas** depuis le dictionnaire `payload`. Le binding PyO3 expose des opérations internes bornées et des erreurs typées, pas une API Python alternative complète.

### 3.3 Enveloppe logique versionnée

Avant tout transport distant, stabiliser une enveloppe requête/réponse commune aux implémentations Python et Rust. La version 1 a quatre genres de message : `request`, `response` (`payload`), `error` (`error.code`, `error.message`) et `cancel` (`request_id` seul). `source`, `trace_context`, `deadline_unix_ms` et `tenant_id` sont facultatifs. Une requête :

```json
{
  "protocol_version": 1,
  "kind": "request",
  "request_id": "uuid",
  "source": {"node_id": "node-a", "plugin": "billing"},
  "target": {"plugin": "inventory", "action": "reserve"},
  "deadline_unix_ms": 0,
  "tenant_id": "tenant-verified-by-the-caller",
  "trace_context": {"traceparent": "...", "tracestate": "..."},
  "payload": {"sku": "A-1", "quantity": 2}
}
```

Comportements attendus :

- `protocol_version` est indépendant des versions XCore, plugin et runtime ; une version majeure inconnue est refusée explicitement, sans repli permissif. Un membre inconnu est ignoré ; un champ obligatoire absent est rejeté. L'enveloppe n'a pas de champ `flags` : ce qu'un destinataire doit comprendre ne s'ajoute que par une nouvelle `protocol_version`.
- Les limites de taille et de profondeur sont appliquées **avant** toute allocation non bornée et couvertes par des tests.
- Les erreurs utilisent un code stable — `invalid_argument`, `not_found`, `permission_denied`, `timeout`, `cancelled`, `overloaded`, `unavailable`, `internal` — et un message non sensible. Aucune panic Rust ni trace interne ne doit être exposée à un plugin.
- Un appel ayant un effet de bord n'est pas réessayé automatiquement sans politique d'idempotence. Une annulation arrête l'attente locale ; elle ne garantit pas l'annulation d'un effet déjà exécuté.
- Cette enveloppe décrit **les données et le versionnement, pas l'authentification réseau**. Secrets, clés API et tokens de session n'y figurent pas.

Le même corpus de messages valides et invalides doit être exécuté dans les chemins Python et Rust : valeurs limites numériques, Unicode, champs optionnels/obligatoires, payload vide, taille et profondeur maximales, timeout, annulation, mapping d'erreurs.

**La spécification §15 a été amendée sur cette structure le 24/12/2026** (écart E1 clos) : `kind`, `target`, `deadline_unix_ms`, pas de champ `flags` — un ajout qu'un destinataire doit comprendre passe par une nouvelle `protocol_version`. Les genres de message, les limites, les règles de JSON strict et le corpus sont arrêtés dans ADR-005 ; l'implémentation Python de référence est `xcore/kernel/protocol/envelope.py`. Le format de `protocol_version` diverge encore de §33 (écart E2). Les écarts et le choix du codec filaire sont traités dans [`V3_DECISIONS.md` § Écarts assumés](V3_DECISIONS.md#écarts-assumés-vs-spécification-normative) et [ADR-005/006/025](V3_DECISIONS.md#registre-des-décisions).

---

## 4. Sémantique distribuée

### 4.1 Contexte tenant de bout en bout

Lorsque la tenancy est activée, chaque appel et événement distribué transporte le contexte du tenant authentifié **comme métadonnée de sécurité**. Le runtime ne doit ni le traiter comme un champ fourni par le payload, ni router accidentellement une opération vers un autre tenant.

```text
principal authentifié → IPC → décision de routage → handler/nœud
                      → événements → services tenant → traces/métriques
```

Le modèle local Python reste la source de vérité pour valider l'identité et le tenant à l'entrée. Le runtime natif propage ce contexte ; le nœud destinataire valide l'identité de l'émetteur **puis** l'autorisation de l'appel avant d'accepter ce tenant. Un en-tête réseau ou un champ arbitraire de payload ne constitue pas une preuve d'identité. Les chemins d'erreur, les messages d'événements et les retries conservent le tenant et l'identifiant de corrélation d'origine.

### 4.2 XBus distribué

XBus reste l'abstraction d'événement côté application : le plugin continue d'émettre via son API existante et le runtime décide si la livraison reste locale ou doit être propagée au cluster. Le déplacement du transport ne doit jamais imposer à un plugin de choisir un nœud.

Un événement distribué contient au minimum : `event_id` unique et topic, scope tenant et nœud source, horodatage et contexte W3C, métadonnées de livraison, payload métier séparé des métadonnées de sécurité.

La sémantique visée est **au moins une livraison**. Les consommateurs doivent tolérer les doublons et peuvent utiliser `event_id` pour dédupliquer. **« Exactement une fois » n'est pas promis.**

### 4.3 Défaillances, retry et circuit breaker

Les défaillances réseau, de nœud, de plugin, de consommateur et de surcharge sont normales. Le runtime distingue les erreurs **temporaires** potentiellement retryables (reset, indisponibilité brève, timeout avant acceptation) des erreurs **permanentes** (validation, autorisation, erreur métier, message mal formé). Les retries ne sont jamais inconditionnels : bornés, respectant l'échéance, sans amplification de charge. Un appel à effet de bord n'est rejoué que si une politique d'idempotence permet de le faire sans dupliquer l'effet.

Chaque chemin distant utilise un circuit breaker `CLOSED` / `OPEN` / `HALF_OPEN`. En cas d'indisponibilité, le routeur retire le nœud défaillant, sélectionne uniquement un nœud éligible en respectant tenant, capacité, politique, délai et idempotence, puis restaure le routage normal après récupération. **Le failover ne transforme jamais une erreur d'autorisation ou métier en opération réessayable.**

### 4.4 Backpressure et surcharge

Les files natives sont **bornées** : aucune file non bornée n'est acceptable. À saturation, le comportement est explicite — `reject`, `block`, `drop` ou `shed` — défini par type de message/événement, et expose des erreurs et métriques observables. Ce ne peut jamais être un comportement implicite.

### 4.5 Santé et observabilité

Le contrôle natif de santé ne dépend pas du code de plugin : il observe disponibilité des nœuds et transports, état des connexions, état XBus, pression des files, latence, taux d'erreur, pression de ressources. Les health checks applicatifs des plugins (`@health_check`) restent compatibles et complémentaires — ils ne remplacent pas la santé du plan de transport.

Les traces préservent le même contexte W3C du HTTP au plugin distant. Attributs visés : `trace`, `span`, `node`, `plugin`, `tenant`, `action`, `latency`, `status`, `transport`, `retry_count`, `circuit_state`.

> Les seuils, capacités, délais, rétentions, cardinalités et politiques de confidentialité correspondants ne sont **pas** fixés ici : voir [`V3_DECISIONS.md`](V3_DECISIONS.md) (ADR-013 à ADR-019).

---

## 5. Sécurité, exploitation et modèle de menaces

### 5.1 Modèle de confiance des nœuds

Une connexion réseau joignable **n'est pas** une identité de nœud. Avant de traiter un appel, un runtime doit authentifier le nœud distant, autoriser l'opération, vérifier l'intégrité du message, valider son tenant et sa version de protocole. Une identité doit être attachée au cluster attendu ; l'adresse seule ne suffit pas.

Le dépôt possède un précédent local : l'IPC sandbox émet un `ipc_id` par requête et vérifie un `ipc_token` par worker à chaque réponse, de sorte qu'une trame forgée écrite directement sur `fd 1` est rejetée. Le principe est transposable à l'échelle cluster (secret par nœud, identifiant de corrélation par message), **mais ce mécanisme local n'est pas un protocole réseau prêt pour la production** : il n'adresse ni la rotation, ni la révocation, ni le rejeu, ni l'authentification mutuelle.

Aucun secret, token de session ou preuve d'identité ne doit figurer dans le payload applicatif.

### 5.2 Versionnement réseau

La version du protocole est indépendante des versions XCore et plugin. Les nœuds négocient une version compatible lors de l'établissement de la relation ; une version majeure incompatible est rejetée explicitement, sans repli silencieux vers un décodage permissif. Les changements d'enveloppe préservent la compatibilité annoncée **ou** incrémentent la version de protocole, avec test de négociation. **La compatibilité de l'API Python et celle du protocole réseau sont deux contrats distincts.**

### 5.3 Échec et arrêt contrôlé

Le modèle de panne inclut crash de plugin/sandbox/processus/nœud, partition réseau, reset de connexion, timeout, échec de consommateur et surcharge temporaire. Une panne isolée ne doit pas arrêter automatiquement tout le cluster. Erreurs, délais, retries et transitions de membership restent traçables sans perdre le contexte tenant.

L'arrêt d'un nœud suit cet ordre logique : (1) cesser d'accepter de nouveaux appels, (2) drainer les appels en cours, (3) drainer les événements, (4) fermer les connexions, (5) quitter le cluster, (6) arrêter le runtime natif, (7) arrêter le runtime Python. L'arrêt doit être déterministe **même si** un plugin ou un pair ne répond plus.

### 5.4 Sûreté mémoire

Le cœur Rust s'appuie sur ownership/borrowing et évite la gestion manuelle de mémoire, les pointeurs bruts et l'état partagé non sûr. Tout `unsafe` est isolé, motivé, documenté, revu et couvert par des tests. Buffers réseau, tailles de messages et files sont bornés ; une entrée invalide ne doit jamais provoquer d'allocation non bornée.

La bibliothèque native reste optionnelle pendant la migration : tant que le chemin natif n'a pas atteint la maturité de production, l'implémentation Python est le fallback de compatibilité. L'absence du module natif produit un **choix explicite de fallback**, pas un échec d'`import xcore`.

### 5.5 Modèle de menaces

**Actifs** : intégrité et confidentialité des messages inter-nœuds ; isolation du tenant vérifié (données, routage, traces, DB/cache/scheduler) ; disponibilité du cluster ; intégrité du plan de contrôle (registre, membership, politiques) ; secrets et surface d'administration.

**Hypothèses de confiance** : un nœud joignable n'est pas de confiance tant qu'il n'est pas authentifié et autorisé ; un `tenant_id` de payload n'est jamais une preuve d'identité ; le code plugin *trusted* est in-process et non sandboxé (acquis V2), et la sandbox ne remplace pas l'authentification inter-nœuds ; le réseau inter-nœuds est hostile par défaut jusqu'à preuve cryptographique ou configurée ; **l'authentification borne qui entre, pas ce qui tourne sur un nœud déjà admis** — un nœud compromis détient des credentials valides, et aucun schéma d'authentification ne le distingue d'un nœud sain (ADR-030).

| Menace | Impact | Mitigation attendue | Preuve / phase |
| :--- | :--- | :--- | :--- |
| Nœud usurpé rejoint le cluster | Exécution/routage non autorisé, fuite tenant | Identité mutuelle, autorisation, rejet explicite des versions inconnues | Phase 3 ; tests authN/authZ |
| Nœud légitime **compromis** | Code arbitraire exécuté sous une identité admise, signature de code forgée, fuite tenant | Racine d'authentification asymétrique, moindre autorité déclarée par nœud, observation par les pairs exportée ; attestation matérielle pour une garantie forte | Phase 3–7 ; **aucune détection aujourd'hui** — voir ADR-030 |
| Rejeu d'un message valide | Action dupliquée (effet de bord) | `request_id` + protection anti-rejeu, idempotence côté destinataire | Phase 3/6 ; tests de rejeu |
| Fuite/contamination tenant inter-nœuds | Violation d'isolation | Tenant comme métadonnée de sécurité, validation après authN, refus d'incohérence | Phase 3–5 ; tests tenant bout-en-bout |
| Message forgé ou altéré | Mauvaise action, confusion de routage | Intégrité des messages, rejet avant routage | Phase 3 ; corpus invalide |
| Payload malformé, trop grand ou trop profond | DoS mémoire/CPU, panic | Limites taille/profondeur avant allocation, erreurs typées | Phase 1 ; fuzz/limites |
| Amplification de retries | Tempête de charge, panne en cascade | Retries bornés, backoff, pas de retry sur erreur permanente | Phase 6 ; tests de charge |
| File non bornée / surcharge | OOM, latence incontrôlée | Files bornées, politique explicite, métriques de pression | Phase 6 ; tests de backpressure |
| Panne en cascade inter-nœuds | Indisponibilité cluster | Circuit breaker, failover tenant-safe, isolation de panne | Phase 6 ; chaos contrôlé |
| Perte/duplication d'événements | Incohérence métier | At-least-once assumé, `event_id`, idempotence consommateur | Phase 5 ; tests doublons/redémarrage |
| Fuite de secrets dans logs/traces/payload | Compromission comptes/nœuds | Pas de secret en payload, redaction, rotation/révocation | Phase 3/7 ; revue + tests |
| Fuite d'info par labels de métriques | Exposition tenant/identifiants | Politique de cardinalité et de confidentialité des labels | Phase 7 |
| Arrêt non déterministe | Requêtes perdues ou dupliquées | Séquence de drain/fermeture/quitte avec délais maximums | Phase 3/7 ; tests d'arrêt |

**Risques propres à la frontière Rust/Python** : bug FFI ou mauvaise gestion du GIL (deadlock, crash) → façade minimale, pas de callback Python depuis un thread Rust, tests de round-trip ; `unsafe` injustifié → isolé/motivé/revu, `clippy -D warnings` ; blocage de la boucle asyncio → opérations bloquantes hors boucle, timeouts explicites ; divergence Python/Rust sur le codec → corpus commun exécuté des deux côtés ; dépendance native absente ou cassée → extension optionnelle et fallback Python.

**Risques projet** : surpromesse de performance (→ baseline publiée, seuils mesurés, aucun gain revendiqué sans preuve) ; dérive de périmètre (→ phases avec critères de sortie) ; coût de l'outillage double (→ chaîne épinglée, crate petit, frontière étroite) ; matrice de wheels incomplète (→ pas d'annonce de plateforme non testée) ; complexité distribuée sous-estimée (→ ADR et tests d'intégration/panne/chaos/charge obligatoires) ; compatibilité des plugins cassée (→ contrat public stable, fallback, guide de migration) ; documentation perçue comme « livré » (→ bannières d'état et distinction acquis V2 / cible V3 / proposition).

### 5.6 Préparation de l'exploitation

Avant d'annoncer un support de déploiement, documenter : versions de protocole supportées et politique de mise à niveau ; ports/adresses et réseau requis ; provisioning et rotation des identités ; limites des pools, buffers et files ; délais et comportement d'arrêt ; métriques et alertes ; procédures de perte de nœud, de partition et de reprise ; matrice OS/architecture/Python des wheels natives.

---

## 6. Compatibilité et migration des plugins

> Règle courte : **un plugin XCore reste un plugin Python qui parle au SDK.** Le runtime natif change le transport sous l'API, pas l'API.

### 6.1 Ce qui ne change pas

| Surface | Engagement |
| :--- | :--- |
| **Langage des plugins** | Les plugins restent écrits en Python. V3 n'introduit pas de SDK Rust pour les plugins. |
| **API publique** | `await ctx.ipc.call(target=..., action=..., payload=...)` et l'API d'événements (`ctx.events.emit(...)`) restent valides. |
| **Transparence d'emplacement** | Le plugin n'a pas à savoir si la cible est locale, sandboxée, sur le même nœud ou sur un nœud distant. |
| **Manifestes et contrat plugin** | `plugin.yaml`, `TrustedBase`/`BasePlugin`, `handle()`, décorateurs SDK (`@cron`, `@interval`, `@health_check`…) conservent leur sens. |
| **Fallback Python** | Extension native absente ou désactivée : XCore continue sur le chemin Python, sans changement de signature observable. |

### 6.2 Ce qui change sous le capot

| Zone | V2 (local) | Cible V3 |
| :--- | :--- | :--- |
| Transport d'un appel IPC | Dispatcher Python / canal subprocess JSON pour sandbox | Routeur natif qui choisit local/sandbox/nœud distant |
| Format sur le réseau | Aucun protocole inter-nœuds | Enveloppe/protocole versionné, authentifié, borné |
| Événements | `XBus` local au processus | Même API ; livraison locale ou distribuée décidée par le runtime |
| Contexte tenant | ContextVar local + wrappers tenant-aware | Même source de vérité locale, propagée et revalidée inter-nœuds |
| Observabilité | Trace W3C HTTP → plugin → IPC sandbox | Même trace étendue aux sauts inter-nœuds |

Le plugin ne reçoit jamais d'objet Rust, de handle de connexion ni d'adresse de nœud.

### 6.3 Règles à respecter dès maintenant

Ce sont déjà de bonnes pratiques V2 ; V3 les rendra obligatoires pour le distribué.

**1. Payloads JSON uniquement.**

```python
# OK
await ctx.ipc.call(target="stock", action="reserve",
                   payload={"sku": "A-1", "quantity": 2})

# À éviter (non portable) : bytes bruts, datetime, objets Python, NaN/Inf
await ctx.ipc.call(target="stock", action="reserve",
                   payload={"blob": b"\x00\x01", "ts": datetime.now()})
```

**2. Ne jamais faire confiance au `tenant_id` du payload.**

```python
# Mauvais : le payload ne fait pas autorité sur le tenant
tenant = payload["tenant_id"]

# Bon : lire le contexte vérifié exposé par le SDK/runtime
tenant = ctx.tenant_id
```

**3. Handlers idempotents quand l'effet est réel.** La sémantique d'événement cible est *au moins une livraison* ; un handler qui crée une facture, débite un stock ou envoie un email doit pouvoir détecter un doublon (par `request_id`, `event_id` ou clé métier).

**4. Rester borné.** Respecter des tailles de payload raisonnables (la limite IPC sandbox est déjà 512 KiB) ; ne pas dépendre de réponses non bornées ni de boucles d'appels sans échéance.

**5. Ne pas dépendre du transport.** Ne pas importer `xcore.kernel.sandbox.*`, ne pas supposer que l'appelant est dans le même processus, ne pas partager d'état mutable global entre plugins pour « éviter l'IPC ».

**6. Erreurs typées, pas de détails internes.** Les erreurs de transport seront normalisées (`timeout`, `unavailable`, `permission_denied`…) ; ne pas parser de traces internes.

**7. Respecter les permissions déclarées.** Le bloc `permissions:` de `plugin.yaml` reste obligatoire (sinon *deny all*), et les appels IPC inter-plugins restent soumis aux règles d'appelant (`allowed_callers`). La distribution ne relâche aucun de ces contrôles.

### 6.4 Matrice de compatibilité visée

| Scénario | Comportement attendu |
| :--- | :--- |
| Plugin V2 existant, payload JSON, pas d'usage interne du runtime | Fonctionne sans modification. |
| Plugin qui passe des objets non JSON | À corriger : rejet explicite côté contrat natif. |
| Plugin qui lit le tenant depuis le payload | À corriger : utiliser le contexte vérifié. |
| Plugin sans `permissions:` | Déjà refusé en V2 (*deny all*). Inchangé. |
| Extension native absente | Fallback Python, même API observable. |
| Extension native désactivée par configuration | Fallback Python, sélection explicite et traçable. |
| Appel vers une cible locale puis distante | Même appel SDK ; seules la latence et les modes d'échec changent. |

### 6.5 Nouveaux modes d'échec à anticiper

Quand le transport distant existera (Phase 3+) : `timeout` / échéance dépassée ; `unavailable` / `overloaded` (nœud ou file saturée) ; `cancelled` (l'effet peut déjà être appliqué) ; `permission_denied` ou erreur de tenant côté destinataire. Les plugins robustes traitent ces erreurs comme des cas normaux (retry applicatif seulement si idempotent, compensation si nécessaire).

### 6.6 Checklist de migration

- [ ] Payloads et résultats JSON-sérialisables (pas de bytes/objets/datetime bruts).
- [ ] Aucun `tenant_id` pris depuis le payload pour une décision de sécurité.
- [ ] Handlers à effet de bord idempotents ou protégés par une clé métier.
- [ ] Aucune dépendance aux internes `xcore.kernel.*` ni au transport.
- [ ] `permissions:` et règles d'appelants déclarés dans `plugin.yaml`.
- [ ] Erreurs `timeout`/`unavailable`/`cancelled` gérées proprement.
- [ ] Tests verts avec le chemin Python (fallback) **et** avec le chemin natif quand il existera.
- [ ] Tailles de payload sous les limites documentées.

---

## 7. Vocabulaire : termes à éviter

Le vocabulaire complet est celui de la spécification. Seuls les faux-amis qui ont déjà causé des confusions sont listés ici.

| Formulation à éviter | Formulation préférée | Raison |
| :--- | :--- | :--- |
| « Tous les plugins sont sandboxés » | « Les plugins *trusted* tournent in-process, non sandboxés ; *sandboxed* et *ephemeral* ont leurs propres modes » | Ne pas suggérer une frontière de sécurité inexistante pour le code trusted. |
| « XCore réécrit en Rust » | « Rust devient le plan d'exécution ; Python reste la surface programmable » | V3 n'abandonne pas Python pour les plugins. |
| « Exactly-once » | « At-least-once + idempotence côté consommateur » | La sémantique exactly-once n'est ni visée ni supposée. |
| « `tenant_id` transmis dans le payload » | « Tenant vérifié issu du contexte authentifié, porté comme métadonnée de sécurité » | Un champ de payload n'est pas une preuve d'identité. |
| « Worker du cluster » | « Nœud » (membre du cluster) ; « worker » = sous-processus sandbox | Deux notions distinctes. |
| « Gain de performance grâce à Rust » | « Gain mesuré sur deux parcours fonctionnellement équivalents, ≥ 5 exécutions » | La compilation seule ne démontre aucun gain. |
| « Protocole figé / garanti » | « Proposition de contrat, à arrêter avant Phase 3 » | Les notes de conception ne sont pas des contrats de production. |
| « Isolation tenant inter-nœuds déjà faite » | « Isolation tenant locale acquise en V2 ; propagation inter-nœuds = cible V3 » | Ne pas confondre le local livré et le distribué à venir. |
| « Le scaffold Rust prouve la faisabilité » | « Aucun code natif n'existe dans le dépôt » | Le scaffold de compilation a été retiré : il ne portait aucune capacité. |
