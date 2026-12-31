# 🗺️ État d'avancement de la Roadmap XCore

Ce document présente l'état actuel du framework XCore par rapport aux objectifs définis dans la roadmap (V1 à V5).

## 📊 Résumé Global

| Version | Focus | État | Progression |
| :--- | :--- | :--- | :--- |
| **V1** | Fondation Kernel | **Terminé** | 100% |
| **V2** | Industrialisation | **Terminé** | 100% |
| **V3** | Distribution (option d'installation — ADR-029) | **Préparation** | 0 % du périmètre runtime distribué (enveloppe de référence exceptée) |
| **V4** | Cloud Native | **Démarré** | 5% |
| **V5** | Intelligence Native | **Concept** | 0% |

---

## 🚀 V1 — Fondation du Kernel
**Objectif : Construire un framework plugin-first solide.**

| Fonctionnalité | État | Localisation / Note |
| :--- | :---: | :--- |
| Plugin Loader | ✅ | `xcore/kernel/runtime/loader.py` |
| Lifecycle Manager | ✅ | `xcore/kernel/runtime/lifecycle.py` |
| Service Container (DI) | ✅ | `xcore/services/container.py` |
| Plugin Manifest (`plugin.yaml`) | ✅ | `xcore/kernel/security/validation.py` |
| Trusted Plugins | ✅ | `xcore/kernel/runtime/activator.py` |
| Sandbox Plugins | ✅ | `xcore/kernel/sandbox/` |
| IPC interne | ✅ | `xcore/kernel/sandbox/ipc.py` |
| Event Bus (XBus) | ✅ | `xcore/kernel/events/bus.py` |
| Configuration centralisée | ✅ | `xcore/configurations/` |
| Permissions système | ✅ | `xcore/kernel/permissions/` |
| Hooks et Middleware | ✅ | `xcore/kernel/runtime/middlewares/` |
| Scanner de sécurité AST | ✅ | `xcore/kernel/security/validation.py` |

---

## ⚡ V2 — Industrialisation
**Objectif : Renforcer le runtime et préparer le distribué.**

| Fonctionnalité | État | Localisation / Note |
| :--- | :---: | :--- |
| ExecutionMode.EPHEMERAL | ✅ | `xcore/kernel/runtime/ephemeral_handler.py` |
| Warm Pool Plugins | ✅ | `xcore/kernel/runtime/warm_pool.py` |
| Schema Registry | ✅ | `xcore/kernel/schema/registry.py` |
| Validation automatique des contrats | ✅ | `xcore/kernel/schema/checker.py` |
| OpenTelemetry complet | ✅ | Vrai `TracerProvider` (console/OTLP-HTTP) — `xcore/kernel/observability/tracing.py` |
| Tracing distribué | ✅ | Propagation W3C traceparent HTTP + IPC sandbox — `http_middleware.py`, `sandbox/ipc.py` |
| Métriques Prometheus | ✅ | `xcore/kernel/observability/metrics.py` |
| Plugin Registry privé | ✅ | `xcore/registry/index.py` |
| Hot Cache avancé | ✅ | Backend étagé (mémoire L1 + Redis L2) — `xcore/services/cache/backends/tiered.py` |
| Optimisations loader | ✅ | Tri topologique par vagues implémenté |

**Maintenance V2 — continue depuis le 31/12/2026 (ADR-029)** : la « fenêtre » qui devait se clore le 31/12/2026 est remplacée par une maintenance sans terme. V2 reste **le** runtime et la ligne `2.x` continue de recevoir des mises à jour régulières (correctifs, performances, sécurité, documentation) ; V3 est une option d'installation par-dessus, pas son successeur. Les problèmes de production restent traités dans les releases 2.x. Voir `CHANGELOG.md`.

---

## 🌐 V3 — Distribution
**Objectif : Sortir du mono-processus.**

**État au 31/12/2026 : conception, plus l'enveloppe de référence; l'implémentation du runtime distribué n'a pas commencé.** L'estimation précédente de 25 % est retirée, car elle ne reposait sur aucun dénominateur ni critère d'achèvement défini. **Une seule pièce de V3 est écrite** : l'enveloppe logique arrêtée par ADR-005 a son implémentation Python de référence (`xcore/kernel/protocol/envelope.py`) et son corpus commun (`tests/fixtures/envelope/`) — et elle n'est **pas branchée** : aucun message ne circule encore sous cette forme et le format du canal sandbox est inchangé. Tout le reste est absent : pas de crate Rust, pas de chaîne de compilation native, pas de transport cluster. Un scaffold de compilation Rust a été introduit puis **retiré** : il ne portait aucune capacité et laissait croire que la Phase 1 avait commencé. Depuis le **31/12/2026** (ADR-029), V3 est une **option d'installation** : la maintenance de la ligne `2.x` est continue, la **Phase 1 — Native Core** n'attend plus la clôture d'une fenêtre, et aucune phase ne retire le chemin Python.

**La documentation de conception V3 tient en trois fichiers, pas plus** : la [spécification normative `V3_NATIVE_RUNTIME_SPEC.md`](V3_NATIVE_RUNTIME_SPEC.md) reste la référence de la cible; [`V3_DESIGN.md`](V3_DESIGN.md) en décline la cible (pourquoi Rust, architecture, frontière Python↔Rust, sémantique distribuée, sécurité, modèle de menaces, compatibilité des plugins); [`V3_DECISIONS.md`](V3_DECISIONS.md) est la source unique de tout ce qui a un statut (registre ADR, écarts assumés vs spécification, questions ouvertes par phase, phases et critères de sortie, référence de performance). La [page MkDocs](../doc/advanced/v3-runtime.md) est l'introduction publique.

**Spécification technique (28/09/2026)** : `roadmap/V3_NATIVE_RUNTIME_SPEC.md` définit Python comme plan de contrôle (plugins, SDK, API, orchestration) et un runtime natif Rust (`xcore-runtime`, embarqué via PyO3) pour l'appartenance au cluster, le transport inter-nœuds, le routage, XBus distribué, le circuit breaker et le failover. Le tableau ci-dessous distingue les fondations mono-nœud déjà présentes du périmètre distribué encore à implémenter.

| Fonctionnalité | État | Localisation / Note |
| :--- | :---: | :--- |
| Enveloppe logique versionnée (ADR-005) | ⚠️ | Implémentation Python de référence `xcore/kernel/protocol/envelope.py` + corpus commun `tests/fixtures/envelope/` (283 cas de décodage, 24 d'encodage, 7 d'échéance). **Non branchée** : le format du canal sandbox est inchangé ; la brancher telle quelle ralentirait le chemin par défaut de V2 (×3 à l'encodage / ×5 au décodage d'un petit message) |
| Codec et transport filaire | ❌ | Ouvert — ADR-006 ; l'enveloppe logique ne présume pas du codec |
| Format de la version de protocole | ❌ | Ouvert — ADR-025, écart **E2** ; `protocol_version: 1` est provisoire |
| Federation statique | ❌ | Non implémenté |
| FederatedHandler | ❌ | Non implémenté |
| Routage inter-nœuds | ❌ | Non implémenté |
| Cluster IPC | ❌ | Non implémenté |
| Distributed Event Bus | ❌ | Non implémenté |
| Fondation d'isolation tenant locale | ✅ | Contexte de requête lié au principal authentifié et wrappers tenant-aware dans `xcore/kernel/tenancy/`; portée mono-nœud |
| Contexte tenant inter-nœuds | ❌ | Requis par les §§9 et 38 de la spécification; transport inter-nœuds absent |
| AgentBase IA | ❌ | Non implémenté |
| Hot Reload Plugins | ✅ | Capacité Python existante via `PluginLoader.reload`; pas un jalon de distribution V3 |
| Service Hot-Swap | ⚠️ | Partiel via reload et Registry dynamique; pas un jalon de distribution V3 |
| Circuit Breaker | ❌ | Non implémenté |
| Failover | ❌ | Non implémenté |

---

## ☁️ V4 — Cloud Native Platform
**Objectif : Transformer XCore en plateforme.**

| Fonctionnalité | État | Localisation / Note |
| :--- | :---: | :--- |
| Marketplace publique | ⚠️ | Client de base présent (`xcore/marketplace/`) |
| Cluster Manager | ❌ | Prévu |
| Auto-scaling | ❌ | Prévu |
| Plugin Store | ❌ | Prévu |
| XCore Hub | ❌ | Prévu |

---

## 🤖 V5 — Intelligence Native
**Objectif : Faire de XCore une plateforme IA-native.**

| Fonctionnalité | État | Localisation / Note |
| :--- | :---: | :--- |
| XMind intégré au kernel | ❌ | Concept |
| Agents distribués | ❌ | Concept |
| MCP Native | ❌ | Concept |
| AI Service Discovery | ❌ | Concept |

---

## 🔍 Analyse Technique (état au 09/12/2026)

### Points Forts
- **Runtime Avancé (V2)** : Le support des plugins éphémères avec Warm Pool est une réussite technique majeure, permettant des performances "cold start" minimales.
- **Sécurité & Performance** : Les optimisations récentes sur l'EventBus et le moteur de permissions ont réduit la latence sur le chemin critique.
- **Observabilité (V2)** : Vrai SDK OpenTelemetry + propagation W3C bout en bout (HTTP → appels plugins → IPC sandbox) — clôt les deux derniers ⚠️ de V2.
- **Isolation tenant locale (fondation de V3)** : les requêtes HTTP sont liées au claim tenant authentifié, le contexte est propagé puis réinitialisé, et les wrappers de services assurent l'isolation locale. La propagation inter-nœuds reste à implémenter pour V3.
- **Durcissement du cycle de vie des plugins (V2, v2.6.0)** : état actif/inactif persistant (`PluginStateStore`) qui survit aux redémarrages, ramasse-miette forcé au unload (jobs scheduler, health checks, abonnements events/hooks, services exportés — fuyaient silencieusement auparavant), et une surface de contrôle HTTP (`/plugins/ipc/registry|enable|disable|audit|events`) avec journal d'audit des appels IPC et de l'activité events/hooks. Voir `CHANGELOG.md` [2.6.0].
- **Hygiène des dépendances (v2.7.0)** : `dependencies` du noyau réduit à ce dont `import xcore` et le boot zero-config ont réellement besoin ; les paquets spécifiques à un backend (drivers DB, Redis, Celery, Alembic, exporteur OTLP) déplacés en extras optionnels — corrige au passage un trou où `prometheus-client` était importé par du code noyau mais uniquement disponible en dépendances dev. Voir `CHANGELOG.md` [2.7.0].
- **Durcissement du sandbox (v2.6.1/v2.6.2)** : 3 techniques d'évasion sandbox confirmées (`asyncio.create_subprocess_exec`/`_shell`, remontée `__subclasses__()` vers un `subprocess.Popen` déjà chargé, `import posix` dynamique) trouvées par test dynamique et corrigées en patchant directement les objets dangereux plutôt qu'en filtrant seulement les imports par nom — voir `reports/sandbox_dynamic_security_analysis_2026-09-28.md`. Par ailleurs, un `execution_mode` non précisé dans `plugin.yaml` retombe désormais sur `sandboxed` plutôt que sur `legacy` (équivalent à `trusted`) — fail-closed au lieu de fail-open. Voir `CHANGELOG.md` [2.6.1]/[2.6.2].
- **Audit de sécurité complet + correctifs (v2.9.x, PRs #321–#327)** : revue approfondie du kernel, du sandbox, de la tenancy et des services (suivi dans `AUDIT.md`). Plusieurs vecteurs d'évasion sandbox fermés (`import __main__`/worker exposant `builtins_open`, accès `os`/`socket`/`subprocess` via attributs `asyncio.*`, `manifest.env` non filtré, interpréteur `venv/bin/python` du plugin exécuté sans signature), obligation d'un claim tenant authentifié valide et rejet d'un `X-Tenant-ID` divergent, clé optionnelle `app.admin_key` pour scoper les routes admin IPC, et `ipc_id`/`ipc_token` par requête pour qu'une réponse worker forgée écrite directement sur fd 1 soit ignorée. Le pattern d'authentification de message IPC implémenté ici est le même mécanisme dont le protocole filaire V3 aura besoin (§15/§25 de `V3_NATIVE_RUNTIME_SPEC.md`) pour la confiance inter-nœuds — précédent éprouvé dans le repo, pas un problème de design nouveau.
- **Durcissement tenancy (arbre de travail actuel)** : contexte tenant/principal sur toute la requête, wrappers tenant-aware stricts, isolation DB PostgreSQL avec validation du schéma, et validation des opérations `KeyService` à tenant explicite sont présents dans l'implémentation et les tests. Ces garanties sont locales au nœud et ne signifient pas que la propagation V3 entre nœuds est achevée.

### Limites connues à suivre dans la maintenance de la ligne `2.x`
- **`self.tracer` / `self.metrics` / `self.health` valent `None` dans les plugins ephemeral/sandboxed** — aucun `PluginContext` injecté dans `sandbox/worker.py`. Le tracing automatique côté superviseur couvre quand même ces appels ; seuls les spans/métriques custom écrits dans le code d'un plugin ephemeral sont affectés.
- **Le cache étagé n'a pas d'invalidation push inter-nœuds** — la fraîcheur du L1 est bornée par le `ttl`, pas garantie immédiate. Compromis assumé et documenté.
- **`ExecutionMode.LEGACY` reste fonctionnellement un pur alias de `TRUSTED`**, et peut toujours être demandé explicitement (`execution_mode: legacy` dans `plugin.yaml`) — seul le défaut *implicite* a changé (v2.6.2), la valeur d'enum elle-même n'a pas été retirée. `LagacyActivator` (coquille dans le nom) reste du code mort, levant `NotImplementedError` inconditionnellement — sans danger (jamais instancié : `PluginLoader` fait pointer `ExecutionMode.LEGACY` vers `TrustedActivator()`) mais à supprimer dans un futur nettoyage.
- **Les plugins Python de confiance ne sont pas sandboxés par les wrappers tenant** — les wrappers ne délèguent plus publiquement aux API DB/cache/scheduler brutes et l'isolation DB non prise en charge échoue explicitement; les attributs internes Python restent accessibles au code de confiance, qui demeure dans la frontière de confiance du processus. V3 devra authentifier les nœuds et propager séparément le contexte tenant sur le réseau.
- **`app.admin_key` est opt-in** — les déploiements qui ne la définissent pas gardent le comportement historique à clé unique pour les routes admin IPC. La définir pour séparer les credentials d'appel de ceux d'administration.

### Chantiers prioritaires (V3, en parallèle de la maintenance `2.x`)
1. **Phase 1 — Native Core** : livrer le crate runtime Rust, les bindings Python, l'abstraction IPC native, la sérialisation et une base de benchmarks, installables en option (ADR-029), le chemin Python restant le défaut.
2. **Transport et fédération** : implémenter l'identité des nœuds, la gestion des connexions, les appels distants, la fédération statique et le routage inter-nœuds.
3. **Comportement distribué** : propager le tenant authentifié et les événements XBus entre nœuds, puis ajouter circuit breaker, retry, failover et backpressure.
4. **Jalon de production** : terminer les tests d'intégration, d'échec, de chaos, de compatibilité, de sécurité, d'observabilité et de charge de la spécification avant de déclarer V3 prête pour la production.
