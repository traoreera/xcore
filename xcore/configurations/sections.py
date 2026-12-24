"""
Dataclasses typées pour chaque section de xcore.yaml.
Toutes ont des valeurs par défaut : zéro config = zéro crash.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class FastAPIConfig:
    """Paramètres passés au constructeur FastAPI()."""

    debug: bool = False
    title: str = "xcore"
    summary: str | None = None
    description: str = "For Plugin Isolation and Orchestration"
    version: str = "0.1.0"
    openapi_url: str | None = "/openapi.json"
    openapi_tags: list[dict[str, Any]] = field(default_factory=list)
    redirect_slashes: bool = True
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/redoc"
    swagger_ui_oauth2_redirect_url: str = "/docs/oauth2-redirect"
    terms_of_service: str | None = None
    contact: dict[str, Any] | None = None
    license_info: dict[str, Any] | None = None
    openapi_prefix: str = ""
    root_path: str = ""
    deprecated: bool = False

    def to_dict(self):
        return {
            "debug": self.debug,
            "title": self.title,
            "summary": self.summary,
            "description": self.description,
            "version": self.version,
            "openapi_url": self.openapi_url,
            "openapi_tags": self.openapi_tags,
            "redirect_slashes": self.redirect_slashes,
            "docs_url": self.docs_url,
            "redoc_url": self.redoc_url,
            "swagger_ui_oauth2_redirect_url": self.swagger_ui_oauth2_redirect_url,
            "terms_of_service": self.terms_of_service,
            "contact": self.contact,
            "license_info": self.license_info,
            "openapi_prefix": self.openapi_prefix,
            "root_path": self.root_path,
            "deprecated": self.deprecated,
        }


@dataclass
class ServerConfig:
    """Paramètres uvicorn pour `xcore worker start api`."""

    app: str = "main:app"
    # Défaut restrictif — les déploiements qui doivent écouter sur toutes
    # les interfaces (conteneur, LB en amont) le déclarent explicitement via
    # integration.yaml (app.server.host) ou XCORE__APP__SERVER__HOST=0.0.0.0.
    host: str = "127.0.0.1"
    port: int = 8000
    workers: int = 1
    reload: bool = False
    log_level: str = "info"
    proxy_headers: bool = True
    forwarded_allow_ips: str = "*"
    lifespan: str = "on"

    def to_dict(self):
        return {
            "app": self.app,
            "host": self.host,
            "port": self.port,
            "workers": self.workers,
            "reload": self.reload,
            "log_level": self.log_level,
            "proxy_headers": self.proxy_headers,
            "forwarded_allow_ips": self.forwarded_allow_ips,
            "lifespan": self.lifespan,
        }


@dataclass
class AppConfig:
    name: str = "xcore-app"
    env: str = "development"  # development | staging | production
    debug: bool = False
    secret_key: bytes = b"change-me-in-production"
    plugin_prefix: str = "/plugin"
    plugin_tags: list[str] = field(default_factory=list)
    # Sel et nombre d'itérations de l'ancienne dérivation PBKDF2 de la clé
    # d'API : sans effet depuis qu'elle est comparée directement (voir
    # kernel/api/router.py). `server_key` reste contrôlée au démarrage en
    # production.
    server_key: bytes | str = b"change-me-in-production"
    server_key_iterations: int = 100_000
    # Clé dédiée aux routes IPC d'admin (enable/disable/reload/load/unload).
    # None → ces routes acceptent secret_key (comportement historique).
    admin_key: bytes | str | None = None
    # Chemin rapide de la route d'appel POST {prefix}/ipc/{plugin}/{action}.
    # false force la route FastAPI d'origine : interrupteur de repli, sans effet
    # sur le comportement (voir kernel/api/router.py, `_CallRoute`).
    fast_call_route: bool = True
    fastapi: FastAPIConfig = field(default_factory=FastAPIConfig)
    server: ServerConfig = field(default_factory=ServerConfig)


@dataclass
class DatabaseConfig:
    name: str = "default"
    type: str = "sqlite"
    url: str = "sqlite:///./xcore.db"
    pool_size: int = 5
    max_overflow: int = 10
    echo: bool = False
    database: str | None = None
    max_connections: int | None = None

    # ── Pool & fiabilité ──────────────────────────────────────
    pool_pre_ping: bool = True
    # Recycle la connexion avant que MySQL/MariaDB ne la coupe
    # Règle : pool_recycle < wait_timeout BDD (SHOW VARIABLES LIKE 'wait_timeout')
    pool_recycle: int = 1800
    # Timeout d'acquisition d'une connexion depuis le pool
    pool_timeout: int = 30
    # Que faire quand une connexion retourne au pool
    # "rollback" (défaut, sûr) | "commit" | "none" (perf max, risqué)
    pool_reset_on_return: str = "rollback"

    # ── Timeouts driver-level ─────────────────────────────────
    # Passés directement au driver (aiomysql, asyncpg, psycopg2…)
    # Exemple MySQL : {"connect_timeout": 10, "read_timeout": 30, "write_timeout": 30}
    # Exemple PostgreSQL asyncpg : {"command_timeout": 30, "timeout": 10}
    connect_args: dict = field(default_factory=dict)

    # ── Isolation & comportement transactionnel ───────────────
    # "READ COMMITTED" | "REPEATABLE READ" | "SERIALIZABLE" | "AUTOCOMMIT"
    isolation_level: str | None = None

    # ── Options d'exécution SQLAlchemy ────────────────────────
    # Ex: {"compiled_cache": None} pour désactiver le cache de requêtes
    execution_options: dict = field(default_factory=dict)


@dataclass
class WorkerConfig:
    enabled: bool = False
    name: str = "App"
    broker_url: str = "redis://localhost:6379/0"
    result_backend: str = "redis://localhost:6379/1"
    task_default_queue: str = "default"
    concurrency: int = 4
    task_soft_time_limit: int = 300
    task_time_limit: int = 360
    broker_connection_retry_on_startup: bool = True
    task_serializer: str = "json"
    result_serializer: str = "json"
    accept_content: list[str] = field(default_factory=lambda: ["json"])
    result_expires: int = 86400
    queues: list[str] = field(default_factory=lambda: ["default"])
    modules: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "WorkerConfig":
        valid = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in valid})

    def to_payload(self) -> dict[str, Any]:
        return {
            "broker_url": self.broker_url,
            "result_backend": self.result_backend,
            "concurrency": self.concurrency,
            "task_soft_time_limit": self.task_soft_time_limit,
            "task_time_limit": self.task_time_limit,
            "broker_connection_retry_on_startup": self.broker_connection_retry_on_startup,
            "task_serializer": self.task_serializer,
            "result_serializer": self.result_serializer,
            "accept_content": self.accept_content,
            "result_expires": self.result_expires,
            "task_queues": self.queues,
            "task_default_queue": self.task_default_queue,
        }


@dataclass
class CacheConfig:
    backend: str = "memory"  # memory | redis | tiered
    ttl: int = 300
    max_size: int = 1000
    url: str | None = None  # requis pour redis et tiered


@dataclass
class SchedulerConfig:
    enabled: bool = True
    backend: str = "memory"  # memory | redis | database
    url: str = "redis://localhost:6379/0"
    # backend "database" : connexion de `services.databases` qui porte la table des
    # baux (`xcore_scheduler_leases`). None = la connexion par défaut (`db`).
    database: str | None = None
    # backend "database" : durée minimale (s) pendant laquelle un bail reste tenu
    # après son acquisition, même si le job finit avant — le temps que tous les
    # processus aient vu le même déclenchement. 0 = libéré dès la fin du job.
    lock_min_hold_seconds: float = 1.0
    timezone: str = "UTC"
    misfire_grace_time: float = 60
    jobs: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class KeysConfig:
    """
    Service `keys` : une clé de chiffrement par organisation, dérivée d'une clé
    maîtresse (HKDF), avec version et rotation — voir services/keys/service.py.

        services:
          keys:
            enabled: true
            master_key: ${XCORE_MASTER_KEY}     # ≥ 32 octets, jamais en clair dans le dépôt
            store: database                     # memory | file | database
    """

    enabled: bool = False
    # Clé maîtresse n°1. Pour faire tourner la clé maîtresse elle-même, ajouter la
    # suivante dans `master_keys` ({2: ...}) SANS retirer celle-ci.
    master_key: str | None = None
    master_keys: dict[Any, str] = field(default_factory=dict)
    # Où vivent les versions de clé de chaque organisation (non secret, mais durable).
    store: str = "file"  # memory | file | database
    path: str = ".xcore/key_versions.json"  # store: file
    database: str | None = None  # store: database — None = connexion par défaut (db)
    # store partagé : relecture périodique, pour voir la rotation d'un autre worker.
    refresh_seconds: float = 60.0


@dataclass
class OutboxConfig:
    """
    Service `outbox` : une intention déposée DANS la transaction de l'appelant, exécutée
    après le commit, au moins une fois — voir services/outbox/service.py.

        services:
          outbox:
            enabled: true        # demande une base SQL dans services.databases
    """

    enabled: bool = False
    # Connexion de `services.databases` qui porte la table (None = `db`). Ce doit être
    # la base où les plugins écrivent : l'intention est validée avec LEUR transaction.
    database: str | None = None
    table: str = "xcore_outbox"
    schema: str | None = None  # PostgreSQL : None = schéma courant de la connexion
    # false : ce processus dépose mais ne répartit pas (un autre s'en charge).
    dispatch: bool = True
    poll_seconds: float = 1.0
    batch_size: int = 20
    # Essais avant la file morte, et recul entre deux essais (base × 2^n, plafonné).
    max_attempts: int = 8
    backoff_seconds: float = 5.0
    max_backoff_seconds: float = 3600.0
    # Durée du bail d'un répartiteur sur une intention : au-delà, un autre la reprend.
    # À garder au-dessus du timeout de la tâche la plus lente.
    lease_seconds: float = 300.0
    # Les intentions envoyées sont purgées après ce délai (0 = jamais) ; leur clé
    # d'idempotence redevient alors disponible.
    retention_seconds: float = 604800.0


@dataclass
class ServicesConfig:
    databases: dict[str, DatabaseConfig] = field(default_factory=dict)
    cache: CacheConfig = field(default_factory=CacheConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    keys: KeysConfig = field(default_factory=KeysConfig)
    outbox: OutboxConfig = field(default_factory=OutboxConfig)
    extensions: dict[str, dict[str, Any]] = field(default_factory=dict)
    xworker: WorkerConfig = field(default_factory=WorkerConfig)
    celery: WorkerConfig | None = None

    def __post_init__(self) -> None:
        if self.celery and not self.xworker.enabled:
            self.xworker = self.celery


@dataclass
class EphemeralConfig:
    """
    Configuration du warm pool pour les plugins Ephemeral.

    pool_size        → nombre d'instances pré-chargées en attente
    max_idle_seconds → durée avant qu'une instance idle soit déchargée
    max_concurrent   → instances simultanées max (cold boot au-delà)
    boot_timeout     → timeout de chargement d'une instance (secondes)

    Dans plugin.yaml :
        execution_mode: ephemeral
        ephemeral:
          pool_size: 3
          max_idle_seconds: 60
          max_concurrent: 10
          boot_timeout: 5
    """

    pool_size: int = 0  # 0 = pas de warm pool (cold boot pur)
    max_idle_seconds: int = 60
    max_concurrent: int = 10
    boot_timeout: float = 5.0

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EphemeralConfig":
        valid = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore
        return cls(**{k: v for k, v in d.items() if k in valid})

    @classmethod
    def default(cls) -> "EphemeralConfig":
        return cls()


@dataclass
class TenancyConfig:
    """
    Configuration du système multi-tenant.

    enabled : active la tenancy (défaut : False). Si activée, chaque route HTTP
        requiert un principal authentifié portant un claim `tenant` ou `user.tenant`,
        SAUF les chemins déclarés dans `public_paths`.
    header / subdomain : sélectionnent un tenant demandé, jamais une identité;
        toute valeur présente doit correspondre au claim authentifié.
    public_paths : les chemins qui n'exigent PAS d'identité, alors même que la
        tenancy est active. Sans eux, une application ne peut pas servir sa page
        de connexion (on n'a pas encore de jeton), ses fichiers statiques ni une
        URL signée : la tenancy exigeait un principal avant d'atteindre la route.
        Un chemin absolu exact (`/auth/login`), ou un préfixe terminé par `/*`
        (`/desk/*`, qui couvre aussi `/desk`). Un chemin public ne devient JAMAIS
        authentifié d'office : si l'appel porte un jeton valide, le tenant est lié
        comme d'habitude; sinon `tenant_id` vaut None et `tenant_authenticated`
        est faux, et c'est à la route de décider. Un motif remontant (`..`) est
        refusé au chargement, et un chemin de requête qui en contient n'est jamais
        reconnu public (sinon `/public/../privé` passerait pour public).
    tenant_claim : le nom du claim qui porte le tenant. None (défaut) garde le
        comportement d'origine : claim `tenant`, à défaut `user.tenant`. Un hôte
        dont le fournisseur d'identité nomme autrement (`tenant_id`) le déclare
        ici, au lieu que chaque requête soit refusée en `tenant_claim_required`.
    default_tenant : tenant de compatibilité lorsque la tenancy est désactivée.
    isolate_cache : préfixe automatiquement les clés cache par tenant_id.
    isolate_db : applique un search_path limité au schéma tenant (PostgreSQL).
        Le schéma doit exister; les autres dialectes échouent explicitement et
        `public` n'est jamais ajouté comme schéma de repli.
    isolate_scheduler : préfixe les job_id APScheduler par tenant_id.
    enforce_ipc : active la vérification `allowed_callers` sur IPC; cela ne
        remplace pas l'authentification tenant des requêtes HTTP.
    """

    enabled: bool = False
    header: str = "X-Tenant-ID"
    subdomain: bool = False
    public_paths: tuple[str, ...] = ()
    tenant_claim: str | None = None
    default_tenant: str = "default"
    isolate_cache: bool = True
    isolate_db: bool = True
    isolate_scheduler: bool = False
    enforce_ipc: bool = True


def public_path_problem(pattern: object) -> str | None:
    """Ce qui cloche dans un motif de `tenancy.public_paths`, ou None s'il est bon.

    Refuser au CHARGEMENT plutôt qu'à la première requête : un motif qui ne correspond à rien laisserait la route
    fermée sans le dire, et un motif trop large ouvrirait sans qu'on le voie. L'étoile n'est admise qu'en fin de
    motif (`/desk/*`) : au milieu, elle demanderait un moteur de glob dont la portée se discute à chaque lecture.
    """
    if not isinstance(pattern, str) or not pattern:
        return "doit être une chaîne non vide"
    if not pattern.startswith("/"):
        return f"« {pattern} » doit commencer par « / » (un chemin absolu)"
    if ".." in pattern.split("/"):
        return f"« {pattern} » ne peut pas contenir « .. »"
    body = pattern[:-2] if pattern.endswith("/*") else pattern
    if "*" in body:
        return f"« {pattern} » : l'étoile n'est admise qu'en fin de motif, sous la forme « /préfixe/* »"
    return None


@dataclass
class PluginConfig:
    directory: str = "./plugins"
    secret_key: bytes = b"change-me-in-production"
    strict_trusted: bool = False
    interval: int = 2  # watcher interval (secondes)
    entry_point: str = "src/main.py"
    # Force une collecte du GC (différée, regroupée) après un unload/reload de
    # plugin et signale les instances qui survivent — voir _ReleaseWatcher.
    gc_after_unload: bool = True
    # Gèle (`gc.freeze()`) le tas du framework juste AVANT le chargement des plugins :
    # la collecte forcée après un unload/reload ne parcourt plus que ce que les plugins
    # ont alloué (mesuré : 17 ms → 0,02 ms de pause du loop sur 87 k objets, #315).
    # Les objets des plugins sont créés après le gel, donc le contrôle de libération
    # (`plugin instance still referenced after unload`) reste entier.
    gc_freeze_baseline: bool = True
    # Un plugin Trusted dont un pas synchrone (entre deux `await`) dépasse ce
    # seuil en ms est signalé comme gelant le event loop (0 = désactivé).
    loop_block_warn_ms: int = 250
    # Au chargement, compare les imports de chaque plugin à ses dépendances déclarées
    # (pyproject.toml, requirements.txt, `dependencies:` du manifeste) et AVERTIT des
    # manquantes — sans bloquer. Le contrôle bloquant est `xcore-plugin-check`, en CI.
    check_dependencies: bool = True
    # Exécute la chaîne de middlewares intégrée dans une seule coroutine (mêmes
    # étages, même ordre, mêmes décisions — voir kernel/runtime/fused_call.py).
    # `false` force la chaîne générique, un middleware après l'autre ; elle sert
    # de toute façon dès qu'un middleware est ajouté par `register_middleware`.
    fused_call_path: bool = True
    snapshot: dict[str, Any] = field(
        default_factory=lambda: {
            "extensions": [".log", ".pyc", ".html"],
            "filenames": ["__pycache__", "__init__.py", ".env"],
            "hidden": True,
        }
    )

    ephemeral: EphemeralConfig = field(default_factory=EphemeralConfig)
    tenancy: TenancyConfig = field(default_factory=TenancyConfig)


@dataclass
class LoggingConfig:
    # false : aucun handler xcore n'est posé et rien n'est émis (benchmarks, hôte qui
    # gère lui-même ses logs). Le champ était accepté mais ignoré avant #315.
    enabled: bool = True
    level: str = "INFO"
    output: str = "text"  # "text" | "json"
    # ignoré si output=text|json
    format: str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    file: str | None = None
    max_bytes: int = 10_485_760
    backup_count: int = 5


@dataclass
class MetricsConfig:
    enabled: bool = False
    backend: str = "memory"  # memory | prometheus | statsd
    prefix: str = "xcore"


@dataclass
class TracingConfig:
    enabled: bool = False
    backend: str = "noop"  # noop | opentelemetry | jaeger
    service_name: str = "xcore"
    endpoint: str | None = None
    # Nombre de spans gardés EN MÉMOIRE pour l'introspection (`Tracer.export()`), les plus
    # récents. Ce n'est pas le pipeline d'export OTel : c'est un historique de débogage, et
    # il doit être borné — une liste sans limite faisait ~562 octets par appel, soit près de
    # 5 Go par jour et par worker à 100 req/s (#305). 0 = ne rien garder.
    max_local_spans: int = 1000


@dataclass
class ObservabilityConfig:
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    tracing: TracingConfig = field(default_factory=TracingConfig)


@dataclass
class SecurityConfig:
    allowed_imports: list[str] = field(default_factory=list)
    forbidden_imports: list[str] = field(default_factory=list)
    rate_limit_default: dict[str, Any] = field(
        default_factory=lambda: {"calls": 100, "period_seconds": 60}
    )


@dataclass
class MarketplaceConfig:
    """
    Configuration du client marketplace.

    Dans xcore.yaml :
        marketplace:
          url: https://marketplace.xcorehub.dev
          api_key: ${XCORE_MARKETPLACE_KEY}
          timeout: 10
          cache_ttl: 300
    """

    url: str = "https://marketplace.xcorehub.dev"
    api_key: str = ""
    timeout: int = 10
    cache_ttl: int = 300


@dataclass
class CORSConfig:
    allow_origins: list = field(default_factory=list)
    allow_credentials: bool = False
    allow_methods: list[str] = field(default_factory=list)
    allow_headers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_origins": self.allow_origins,
            "allow_credentials": self.allow_credentials,
            "allow_methods": self.allow_methods,
            "allow_headers": self.allow_headers,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "CORSConfig":
        return cls(
            allow_origins=value.get("allow_origins", []),
            allow_credentials=value.get("allow_credentials", False),
            allow_methods=value.get("allow_methods", []),
            allow_headers=value.get("allow_headers", []),
        )


@dataclass
class MiddleParams:
    type: Literal["internal", "external", "events"] = (
        "external"  # add events bus systeme
    )
    name: str = ""
    value: Any = None


@dataclass
class MiddlewareConfig:
    name: str
    module: str | None = None
    config: list[MiddleParams] = field(default_factory=list)


@dataclass
class XcoreConfig:
    app: AppConfig = field(default_factory=AppConfig)
    plugins: PluginConfig = field(default_factory=PluginConfig)
    services: ServicesConfig = field(default_factory=ServicesConfig)
    observability: ObservabilityConfig = field(default_factory=ObservabilityConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    marketplace: MarketplaceConfig = field(default_factory=MarketplaceConfig)
    tenancy: TenancyConfig = field(default_factory=TenancyConfig)
    raw: dict[str, Any] = field(default_factory=dict)
    middleware: list[MiddlewareConfig] = field(default_factory=list)
    cors: CORSConfig = field(default_factory=CORSConfig)

    def __post_init__(self) -> None:
        # Source de vérité unique : la section racine `tenancy:` est celle lue
        # par le superviseur via `plugins.tenancy` (même objet partagé).
        self.plugins.tenancy = self.tenancy
