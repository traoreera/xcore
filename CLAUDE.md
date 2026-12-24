# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# CLAUDE.md — xcore

## Présentation

**xcore v2.11.0** — framework d'orchestration plugin-first construit sur FastAPI.
Charge, isole et gère des plugins modulaires dans un environnement sandboxé.

- **Language** : Python 3.12+
- **Framework** : FastAPI + uvicorn
- **Dépendances** : Poetry
- **Config** : `integration.yaml` (principal) — pas `xcore.yaml`
- **CLI** : `poetry run xcli`

---

## Commandes essentielles

```bash
# Démarrer l'API en dev
poetry run xcli worker start api

# Tests
make test                                                       # suite complète avec coverage
make test-cov                                                   # tests + rapport HTML de coverage
poetry run pytest tests/ -x -q                                  # rapide, stoppe au 1er échec
poetry run pytest tests/unit/kernel/test_supervisor.py -x -q   # fichier unique
poetry run pytest tests/ -k "test_boot" -x                     # filtrer par nom

# Lint & format
make lint-fix    # auto-corrige (black + isort)
make lint-check  # vérifie sans modifier (utilisé par CI)

# Build docs
poetry run mkdocs build
poetry run mkdocs serve          # preview local

# Sécurité
make auto-security               # Bandit scan
```

---

## Architecture clé

```
xcore/
├── kernel/
│   ├── api/           # contract.py (TrustedBase, BasePlugin), context.py (PluginContext)
│   ├── observability/ # logging.py (XcoreLogger), metrics.py, tracing.py, health.py
│   ├── runtime/       # lifecycle.py, loader.py, supervisor.py, activator.py
│   │                  # ephemeral_handler.py, warm_pool.py (pool d'instances préchauffées)
│   ├── tenancy/       # middleware.py, services.py (TenantAwareDB/Cache/Scheduler)
│   ├── protocol/      # envelope.py — enveloppe logique versionnée V3 (référence Python, non branchée)
│   └── permissions/   # engine.py
├── services/
│   ├── scheduler/     # service.py — APScheduler + lock distribué (Redis, ou lease.py en base)
│   ├── keys/          # service.py — clé par organisation (HKDF), versions, rotation
│   ├── outbox/        # service.py — intentions dans la transaction, exécutées après commit
│   ├── cache/         # service.py + backends/
│   └── database/      # manager.py + adapters/
├── configurations/    # loader.py, sections.py
└── sdk/               # base classes + décorateurs pour développeurs de plugins
```

**Flux d'un appel HTTP :**
```
HTTP → TenantMiddleware → Router → supervisor.call()
     → IPCAuthMiddleware → TracingMiddleware → RateLimitMiddleware
     → AuthResolverMiddleware → ActionPermissionMiddleware
     → PermissionMiddleware → RetryMiddleware → _dispatch()
     → ContextVar tenant_id mis à jour → handler.call() → Plugin.handle()
```
`AuthResolverMiddleware` résout le `principal` courant (voir `kernel/api/auth.py`,
`get_current_principal()`) via l'`AuthBackend` enregistré. `ActionPermissionMiddleware`
applique `@action(permissions=[...], permission_groups=[[...], ...])` contre ce
principal — système séparé de `PermissionEngine`/`PolicySet` (ACL plugin-à-plugin).

---

## Conventions de code

### Logging — TOUJOURS utiliser get_logger (jamais logging.getLogger)

```python
from xcore.kernel.observability import get_logger
logger = get_logger("xcore.mon.module")

# Champs structurés en kwargs — jamais de f-strings dans les messages
logger.info("connexion établie", adapteur="db", type="postgresql")
logger.error("échec chargement", plugin="xlicense", erreur=str(e))
logger.debug("transition d'état", plugin="xlicense", de="loading", vers="ready")
```

### Observabilité dans un plugin

```python
class Plugin(TrustedBase):
    async def handle(self, action, payload):
        # Propriétés directes sur TrustedBase — pas self.ctx.metrics
        self.logger.info("action reçue", action=action)
        self.metrics.counter("calls_total", labels={"plugin": "shop"}).inc()

        with self.tracer.span("process") as span:
            span.set_attribute("action", action)
            result = await self._process(payload)

        @self.health.register("shop.db")
        async def check():
            return await self.get_service("db").health_check()
```

### Scheduler — pattern _JOB_REGISTRY

Le scheduler utilise un registre module-level + dispatcher picklable pour contourner la limite de pickle de RedisJobStore. **Ne jamais passer de bound methods directement à `add_job`** — le service s'en charge automatiquement.

Les jobs sont sécurisés contre les doublons en multi-workers via un lock Redis (`xcore:sched:lock:<job_id>`).

### Multi-tenancy — ContextVar, pas mutation

Le tenant courant est stocké dans `_current_tenant_id: ContextVar[str]` dans `tenancy/services.py`. Les services `TenantAwareDB/Cache/Scheduler` lisent ce ContextVar dynamiquement à chaque opération.

**Ne jamais muter `instance.ctx.services` à chaque requête** — c'est une race condition. Le wrapping se fait UNE FOIS au `on_load` du plugin, et le ContextVar change par requête.

```python
# Dans supervisor._dispatch — correct
token = _current_tenant_id.set(tenant_id)
try:
    return await handler.call(action, payload)
finally:
    _current_tenant_id.reset(token)
```

---

## Configuration YAML (sections importantes)

```yaml
# integration.yaml
services:
  scheduler:
    enabled: true
    backend: redis      # "memory" | "redis"
    timezone: Europe/Paris
    url: redis://localhost:6379/1

observability:
  logging:
    level: DEBUG
    output: json        # "text" | "json" — LU par le loader (champ output)
    file: log/app.log
  metrics:
    backend: prometheus # "memory" | "prometheus"

tenancy:
  enabled: false        # true pour activer l'isolation multi-tenant
  isolate_db: true
  isolate_cache: true
  isolate_scheduler: false
```

---

## Développement de plugins

Structure minimale :
```
app/plugins/mon_plugin/
├── plugin.yaml   # manifest (name, version, execution_mode, permissions)
└── src/
    └── main.py   # class Plugin(TrustedBase)
```

```python
# src/main.py
from xcore import TrustedBase, ok, error
from xcore.sdk import cron, interval, health_check

class Plugin(TrustedBase):

    async def on_load(self):
        self.db = self.get_service("db")
        self.logger.info("plugin chargé")

    @cron("0 3 * * *")           # décorateur SDK — enregistré automatiquement
    async def nightly_cleanup(self):
        ...

    @health_check("mon_plugin.db")
    async def check_db(self) -> tuple[bool, str]:
        try:
            await self.db.execute("SELECT 1")
            return True, "ok"
        except Exception as e:
            return False, str(e)

    async def handle(self, action, payload):
        if action == "ping":
            return ok(msg="pong")
        return error("action inconnue")
```

---

## Tests

```
tests/
├── unit/           # tests sans I/O externe
├── integration/    # tests avec Redis + SQLite
├── fixtures/       # données partagées
├── conftest.py
└── pytest.ini      # asyncio_mode = auto
```

Variables d'environnement pour les tests :
```bash
DATABASE_URL=sqlite:///./test.db
REDIS_URL=redis://localhost:6379/0
SECRET_KEY=test-secret-key
```

---

## CI/CD

| Workflow | Déclencheur | Ce qu'il fait |
|----------|-------------|---------------|
| `ci.yml` | push/PR sur `main`, `features` | lint (black+isort+flake8), mypy, tests+coverage |
| `pr.yml` | PR sur `main`, `features` | titre PR (conventional commits), taille PR, tests rapides |
| `docs.yml` | push sur `main` + PR + tag | build MkDocs (strict) + deploy Netlify (prod + deploy preview) — secrets `NETLIFY_AUTH_TOKEN` + `NETLIFY_SITE_ID` |
| `security.yml` | push + lundi 7h | pip-audit, bandit, gitleaks |
| `release.yml` | tag `v*.*.*` | tests, build wheel, GitHub Release |

Le cache `.venv` est clé sur `poetry.lock` — un changement de dépendances invalide automatiquement le cache.

---

## Pièges connus

- **`poetry add` en CI** — NE JAMAIS faire `poetry add` dans un workflow CI, ça mute `poetry.lock`. Utiliser `poetry run pip install <pkg> --quiet` à la place.
- **`make lint-check`** — le Makefile s'appelle `makefile` (minuscule), mais `make` le trouve sur Linux.
- **Dossiers `extensions/` et `plugins/`** — n'existent pas dans le repo racine. Ne pas les référencer dans les outils CI/bandit.
- **`logging.getLogger()`** — NE PAS utiliser. Toujours `get_logger()` de `xcore.kernel.observability`.
- **Branche principale** : `main`. Ne pas confondre avec les branches de feature (`add-ephemeral`, etc.).
- **Seuil de coverage** : `fail_under = 80` dans `pyproject.toml` (`branch = true`). Le CI échoue en dessous. Patcher les imports locaux dans `boot()` au niveau du module source (`xcore.services.container.ServiceContainer`) et non au niveau `xcore`.
- **`asyncio_mode = auto`** dans `pyproject.toml` — pas besoin de `@pytest.mark.asyncio` sur chaque test async.
- **`permissions:` obligatoire dans plugin.yaml** — sans ce bloc, le plugin reçoit `DENY ALL` et toutes ses actions sont refusées au runtime. Schéma : liste de `{resource, actions, effect}` (ex. `- resource: "*"` / `actions: ["*"]` / `effect: allow`). Idem `allowed_callers:` pour les appels IPC entrants.
- **Tâches de fond d'un plugin** — `ctx.spawn_task()`, jamais `asyncio.create_task()` brut : seules les tâches suivies par le kernel sont annulées *et attendues* au unload/reload. Une tâche brute épingle l'ancienne génération du plugin (visible dans les logs : `plugin instance still referenced after unload`).
- **`self._services` d'un plugin est le dict partagé du `ServiceContainer`** (`LifecycleManager._services`) : n'y écrire que des services *exportés* par le plugin. `propagate_services()` ignore ce qui est identique à l'objet injecté (`_injected_services`) — ne jamais réintroduire un `update()` brut des services injectés (proxy de ramasse-miette, wrappers tenant) dans ce dict : ça casse le reload/load de tous les plugins.
- **`get_service()` des services noyau** — `PluginContext.get_service()` sert les services noyau (`PluginRegistry.is_core_service`) depuis `ctx.services` du plugin, pas depuis le registre (qui contient les objets bruts après le boot : le suivi des jobs et l'isolation tenant seraient contournés).
- **Plugins Ephemeral** — chaque instance poolée est un `LifecycleManager(..., pooled=True)` : espace de noms `sys.modules` propre, pas de désinscription du registre à l'unload.
- **Route d'appel HTTP** (`POST {prefix}/ipc/{plugin}/{action}`) — servie par un chemin rapide (`_call_route_class`, `kernel/api/router.py`) qui rend la requête à la route FastAPI d'origine dès qu'elle sort du cas nominal ou que la garde `_fast_call_provider` ne reconnaît plus la route (dépendances ajoutées par l'application, autre classe de réponse) ; il ne s'active que si le routeur garde la classe de route standard, et s'efface quand FastAPI suit la requête (traçage OpenTelemetry actif). Toute règle — clé, tenant, principal, mise en forme du résultat — vit dans les aides partagées `_tenant_and_principal` / `_call_response` : ne jamais la changer dans un seul des deux chemins. `test_http_call_route.py` compare les deux sur 1 500 requêtes aléatoires et vérifie que le chemin rapide reste actif avec le FastAPI installé. La route d'appel est alors déclarée EN TÊTE du routeur : toute nouvelle route `POST /{plugin_name}/<nom>` doit ajouter `<nom>` à `RESERVED_ACTIONS`. `app.fast_call_route: false` rend le routeur d'avant, ordre des routes compris.
- **Routes de plugin** — monter/retirer via `Xcore._mount_plugin_router` / `_unmount_plugin_router` (suivi des objets route) ; `app.routes` n'a pas de setter et les `_IncludedRouter` de FastAPI ≥ 0.14x n'ont pas de `.path`.
- **Budget CPU du sandbox** — `RLIMIT_CPU` est cumulatif : limite souple réarmée par requête dans `worker.py` (`_arm_cpu_budget`), limite dure = plafond de vie du worker (`max_cpu_lifetime_seconds`), recyclage propre via `RECYCLE_EXIT_CODE`. Ne pas reposer une limite unique au démarrage.
- **Worker sandbox = modules feuilles** — `worker.py` charge `observability/logging.py`, `sandbox/codes.py` et `yamlio.py` par leur FICHIER (`worker._leaf`) pour ne pas exécuter `xcore/__init__.py`. Ces trois modules ne doivent gagner aucun import xcore (gardé par `test_sandbox_worker_imports.py`).
- **Canal IPC sandbox = lecture directe** — `open_worker_channel` (`sandbox/ipc.py`) lance le worker avec un pipe que le canal lit lui-même : `process.stdout` vaut `None`, et le canal se ferme avec le process — `SandboxProcessManager._kill` tue D'ABORD le worker, puis ferme le canal : rien de ce qui arrête un worker ne doit attendre qu'il lise ou écrive encore (`StreamWriter.close()` attend que son tampon se vide ; `IPCChannel.close()` l'abandonne, et l'écriture d'une requête est sous la même échéance que sa réponse). Hors d'un appel rien n'est interprété ni lu au-delà d'un bloc (`_stash`, lecture suspendue) : ne jamais traiter une ligne sans requête en attente, c'est ce qui borne ce qu'un plugin coûte au kernel en écrivant sur fd 1. Un seul minuteur par canal (`_on_watchdog`), pas de `wait_for`/`call_later` par appel. `test_sandbox_ipc_direct.py` joue chaque scénario sur asyncio ET sur uvloop (la boucle de production).
- **Réponses du worker sandbox** — toute ligne écrite par `worker.py`, réponse de repli comprise, porte l'`ipc_id` et l'`ipc_token` de sa requête ; sinon le kernel la compte comme ligne parasite et l'appelant attend tout son délai. Ces deux valeurs ne sont jamais écrites dans un objet venu du plugin (`_serve` estampille une copie) et le kernel les retire du résultat à la réception (`IPCChannel._on_line`) : ni le plugin ni ses appelants ne doivent connaître le jeton. À l'arrêt, `_IPCServer.finish()` attend que stdout soit vidé — sortir avant tronque les grosses réponses. Les requêtes sont servies depuis `_IPCServer.data_received` (pas de `StreamReader`). Le worker reste sur la boucle asyncio standard : sous uvloop, `loop.subprocess_exec` et les sockets passent par libuv et contourneraient les gardes posées sur `subprocess`/`os`/`socket`.
- **Verrou du scheduler** — `backend: redis` ou `backend: database` (bail en base, `scheduler/lease.py`) ; `memory` n'a AUCUN verrou. Toute échéance se compare sur l'horloge de la base (`sqlexec.NOW_EPOCH`), jamais celle du process.
- **Clés de config** — un champ ajouté à une dataclass de `sections.py` doit aussi être lu dans `loader.py` ; une clé YAML inconnue est signalée (`unknown_config_keys`).
- **Services en base du noyau** (baux, versions de clés, outbox) — passer par `services/database/sqlexec.py` (une instruction par transaction, moteur sync ou async), jamais par les sessions des plugins. Dans la transaction d'un APPELANT (outbox.defer), pas d'`IntegrityError` : `ON CONFLICT DO NOTHING` / `INSERT IGNORE`.
- **Chemin d'appel fusionné** — tant que la chaîne est celle d'origine, `supervisor.call` n'exécute pas les sept middlewares en chaîne mais `FusedCallPath` (`kernel/runtime/fused_call.py`), qui appelle leurs méthodes de décision (`refuse()`, `resolve()`, `policy()`, `open_span()`…) dans une seule coroutine. Modifier le `__call__` d'un middleware intégré sans passer par ces méthodes ne change QUE la chaîne générique : la logique doit vivre dans la méthode partagée. `tests/unit/kernel/test_fused_call_path.py` compare les deux chemins sur 1 500 scénarios aléatoires et doit rester vert. `plugins.fused_call_path: false` force la chaîne générique.
- **Enveloppe V3** (`kernel/protocol/envelope.py`) — implémentation Python de RÉFÉRENCE de l'enveloppe d'ADR-005, **pas branchée** sur le canal sandbox (son format est inchangé). Module feuille : bibliothèque standard seule, gardé par `test_envelope.py`. `tests/fixtures/envelope/corpus.json` est le corpus commun Python/Rust : **une règle change dans le corpus d'abord**, puis dans le module (format dans le `README.md` voisin). Les chemins courts de `_members` ne font qu'ACCEPTER — au moindre doute ils rendent la main à `_members_exact`, qui fait foi ; profondeur et demi-couples se contrôlent sur les octets (`_scan`), pas sur l'objet analysé. Aucune clé `runtime.native` dans la configuration tant qu'aucune extension native n'existe (ADR-021).
- **Tests d'intégration du reload** — utiliser un vrai `PluginRegistry` + `ServiceContainer` (+ `register_core_service` pour simuler « après boot »), pas des `MagicMock` : les mocks avaient masqué ces bugs.
