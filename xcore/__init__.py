"""
xcore v2 — Framework modulaire plugin-first avec intégration de services.

Quickstart:
    ```python
        from xcore import Xcore

    app = Xcore()
    await app.boot()

    # Accès au plugin manager
    result = await app.plugins.call("my_plugin", "my_action", {...})

    # Accès aux services intégrés
    db    = app.services.get("db")
    cache = app.services.get("cache")
    ```
"""

from __future__ import annotations

import contextlib
import gc
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi import FastAPI

from .__version__ import __version__
from .configurations.sections import MiddlewareConfig
from .kernel.api import (
    AuthBackend,
    AuthPayload,
    get_auth_backend,
    get_current_user,
    register_auth_backend,
    unregister_auth_backend,
)
from .kernel.api.contract import BasePlugin, TrustedBase, error, ok
from .kernel.api.middleware import Middlewares
from .kernel.events.bus import EventBus
from .kernel.events.hooks import HookManager
from .kernel.observability import (
    HealthChecker,
    MetricsRegistry,
    Tracer,
    configure_logging,
    create_metrics_registry,
    get_logger,
)
from .kernel.runtime.lifecycle import LifecycleManager
from .kernel.runtime.loader import PluginLoader
from .kernel.runtime.supervisor import PluginSupervisor
from .kernel.security.signature import sign_plugin, verify_plugin
from .registry.index import PluginRegistry
from .services import ServiceContainer

__all__ = [
    "MiddlewareConfig",
    "MetricsRegistry",
    "__version__",
    "Xcore",
    "PluginLoader",
    "LifecycleManager",
    "PluginSupervisor",
    "EventBus",
    "HookManager",
    "BasePlugin",
    "TrustedBase",
    "ok",
    "error",
    "sign_plugin",
    "verify_plugin",
    "ServiceContainer",
    "PluginRegistry",
    "get_logger",
    "AuthBackend",
    "AuthPayload",
    "get_auth_backend",
    "get_current_user",
    "register_auth_backend",
    "unregister_auth_backend",
]


class Xcore:
    """
    Point d'entrée unique du framework v2.

    Orchestre :
      - Le kernel (runtime, sandbox, permissions, events)
      - Les services intégrés (BDD, cache, scheduler)
      - Le registry de plugins
      - L'observabilité (logs, métriques, traces, health)

    Usage FastAPI:
       ``` from contextlib import asynccontextmanager
        from fastapi import FastAPI
        from xcore import Xcore

        xcore = Xcore(config_path="xcore.yaml")

        @asynccontextmanager
        async def lifespan(app):
            await xcore.boot(app)
            yield
            await xcore.shutdown()

        app = FastAPI(lifespan=lifespan)
        ```

    Usage standalone:
    ```
        xcore = Xcore()
        await xcore.boot()
        result = await xcore.plugins.call("my_plugin", "ping", {})
        await xcore.shutdown()
    ```
    """

    def __init__(self, config_path: str | None = None):
        from .configurations.loader import ConfigLoader

        self._config = ConfigLoader.load(config_path)
        self._booted = False

        # Sous-systèmes — instanciés dans __init__ pour les décorateurs
        self.events = EventBus()
        self.hooks = HookManager()

        # Sous-systèmes instanciés lazily à boot()
        self.services: ServiceContainer | None = None
        self.plugins: PluginSupervisor | None = None
        self.registry: PluginRegistry | None = None

        self._app: "FastAPI | None" = (
            None  # référence conservée pour remount après reload
        )
        # Objets route réellement ajoutés à l'app par plugin — la seule façon
        # fiable de les retirer, quelle que soit la façon dont la version de
        # FastAPI installée stocke un router inclus (voir _mount_plugin_router).
        self._plugin_routes: dict[str, list[Any]] = {}

        self._logger = get_logger("xcore")
        self._gc_frozen = False

    @property
    def server(self):
        return self._config.app.server.to_dict()

    @property
    def fastapi(self):
        return self._config.app.fastapi.to_dict()

    def setup(self, app: "FastAPI") -> "Xcore":
        """
        Enregistre les middlewares sur l'app FastAPI.
        Doit être appelé AVANT le démarrage (avant uvicorn / lifespan).

        Usage :
            xcore = Xcore()
            app = FastAPI(lifespan=lifespan)
            xcore.setup(app)          # ← ici, avant que l'app démarre
        """

        def _lazy_service(name: str):
            """Résout le service au moment de la requête, pas à l'enregistrement."""
            if self.services is None:
                raise RuntimeError(f"Service '{name}' requested before boot()")
            return self.services.get(name)

        from .kernel.observability.http_middleware import TraceContextMiddleware
        from .kernel.tenancy import TenantMiddleware

        # Middleware le plus externe : extrait le traceparent entrant avant tout
        # le reste de la pile (TenantMiddleware compris).
        app.add_middleware(TraceContextMiddleware)

        # TenantMiddleware toujours présent — si disabled, injecte juste default_tenant
        app.add_middleware(TenantMiddleware, config=self._config.tenancy)

        Middlewares(
            config=self._config.middleware,
            prototypes=_lazy_service,
            event_bus=self.events,
        ).configure(app, self._logger)
        return self

    async def boot(self, app=None) -> "Xcore":
        """Démarre tous les sous-systèmes dans le bon ordre."""

        if self._booted:
            return self

        configure_logging(self._config.observability.logging)
        self._logger.info("xcore starting", version=__version__)

        # 0. Validation clés secrètes en production

        self._validate_secret_keys()

        # etape intermediare
        # configuration de l'observabilite
        self.metrics = create_metrics_registry(self._config.observability.metrics)
        self.tracer = Tracer(
            self._config.observability.tracing.service_name,
            self._config.observability.tracing,
        )
        self.health = HealthChecker()

        # 1. Services (BDD, cache, scheduler)
        from .services import ServiceContainer

        self.services = ServiceContainer(self._config.services)
        self.services.load_default_providers()
        await self.services.init()

        # Enregistrement auto des health checks pour chaque service
        for svc_name, svc in self.services.as_dict().items():
            if hasattr(svc, "health_check"):
                # Capture par valeur
                _svc = svc
                _name = svc_name

                @self.health.register(_name)
                async def _check(_s=_svc):
                    return await _s.health_check()

        # 2. Registry des plugins
        self.registry = PluginRegistry(self._config)

        # 4. Kernel Context & Plugin supervisor (runtime + sandbox)
        from .kernel.context import KernelContext

        ctx = KernelContext(
            config=self._config.plugins,
            services=self.services,
            events=self.events,
            hooks=self.hooks,
            registry=self.registry,
            metrics=self.metrics,
            tracer=self.tracer,
            health=self.health,
            log_level=self._config.observability.logging.level.upper(),
        )
        self.plugins = PluginSupervisor(ctx)

        self._freeze_gc_baseline()
        await self.plugins.boot()
        self.plugins_lists = self.plugins.list_plugins()
        self._start_outbox()

        # Remonte les routes FastAPI après tout reload programmatique
        async def _on_plugin_reloaded(event):
            plugin_name = event.name.split(".")[1]
            self._remount_plugin_router(plugin_name)

        self.events.subscribe("plugin.*.reloaded", _on_plugin_reloaded)

        # Retire les routes FastAPI d'un plugin désactivé/déchargé — sans elles,
        # les routes restaient montées indéfiniment après un unload ou disable().
        async def _on_plugin_unloaded(event):
            plugin_name = event.name.split(".")[1]
            self._unmount_plugin_router(plugin_name)

        self.events.subscribe("plugin.*.unloaded", _on_plugin_unloaded)

        # 5. Attache le router FastAPI si une app est fournie
        if app is not None:
            self._app = app
            self._attach_router(
                app,
                prefix=self._config.app.plugin_prefix,
                tags=self._config.app.plugin_tags,
            )

        self._booted = True
        self._logger.info("xcore ready")
        return self

    async def shutdown(self) -> None:
        if not self._booted:
            return
        self._logger.info("xcore shutting down")
        # Le répartiteur de l'outbox appelle des plugins : il s'arrête avant eux, sinon
        # chaque intention en cours compterait un échec contre un plugin déjà déchargé.
        outbox = self.services.get_or_none("outbox") if self.services else None
        if outbox is not None:
            await outbox.stop()
        if self.plugins:
            await self.plugins.shutdown()
        if self.services:
            await self.services.shutdown()
        if self.tracer:
            self.tracer.shutdown()
        if self._gc_frozen:
            # Rend au collecteur ce qui a été gelé : un process qui re-boote (tests,
            # rechargement à chaud de l'hôte) ne doit pas accumuler des tas gelés.
            gc.unfreeze()
            self._gc_frozen = False
        self._booted = False
        self._logger.info("xcore stopped")

    def _start_outbox(self) -> None:
        """Branche l'outbox sur le superviseur et démarre son répartiteur (#309)."""
        outbox = self.services.get_or_none("outbox") if self.services else None
        if outbox is None:
            return
        plugins = self.plugins

        async def _call(plugin: str, action: str, payload: dict, tenant_id: str):
            # caller="outbox" : les intentions passent par IPCAuthMiddleware comme
            # n'importe quel appelant — le plugin cible doit l'autoriser dans
            # allowed_callers. caller=None serait un bypass de la ACL IPC.
            return await plugins.call(
                plugin, action, payload, tenant_id=tenant_id, caller="outbox"
            )

        outbox.bind(_call)
        outbox.start()

    def _freeze_gc_baseline(self) -> None:
        """
        Gèle le tas du framework avant le chargement des plugins (#315).

        Après un unload/reload, `_ReleaseWatcher` force un `gc.collect()` complet DANS le
        loop : sa pause est proportionnelle au nombre d'objets suivis, dont l'écrasante
        majorité (fastapi, pydantic, services…) existe avant le premier plugin et ne
        mourra jamais. Les déplacer en génération permanente ramène la pause à ce que
        les plugins ont alloué — mesuré : 17 ms → 0,02 ms sur 87 k objets.

        Le gel se fait AVANT les plugins, jamais après : leurs cycles de références
        restent visibles du collecteur, donc le contrôle de libération reste entier.
        """
        if not getattr(self._config.plugins, "gc_freeze_baseline", True):
            return
        gc.collect()
        gc.freeze()
        self._gc_frozen = True
        # `get_freeze_count()` recompte tout le tas gelé (plusieurs millisecondes) :
        # seulement si la ligne sera réellement écrite.
        if self._logger.isEnabledFor(logging.DEBUG):
            self._logger.debug("gc baseline frozen", objects=gc.get_freeze_count())

    def _mount_plugin_router(
        self, app, plugin_name: str, plugin_router, prefix: str, tags: list[str]
    ) -> str:
        """
        Monte le router d'un plugin sous `<prefix>/<plugin_name>` et mémorise les
        objets route que `include_router()` a ajoutés à l'app.

        Les retrouver par leur `path` ne marche plus : depuis FastAPI 0.14x,
        `include_router()` stocke un `_IncludedRouter` sans attribut `path`. On
        compare donc les routes de l'app avant/après l'inclusion.
        """
        from fastapi import APIRouter

        plugin_prefix = f"{prefix}/{plugin_name}"
        mounted: Any = plugin_router
        if not getattr(plugin_router, "prefix", "").startswith("/plugins/"):
            # Préfixe automatique si le plugin n'a pas déjà /plugins/...
            mounted = APIRouter(prefix=plugin_prefix, tags=tags)
            mounted.include_router(plugin_router)

        before = {id(r) for r in app.router.routes}
        app.include_router(mounted)
        self._plugin_routes[plugin_name] = [
            r for r in app.router.routes if id(r) not in before
        ]
        app.openapi_schema = None  # force regen du schéma OpenAPI
        return getattr(mounted, "prefix", plugin_prefix)

    def _unmount_plugin_router(self, plugin_name: str) -> None:
        """
        Retire de l'app FastAPI toutes les routes montées pour ce plugin.

        FastAPI n'offre pas de désinscription native d'un routeur. On retire les
        objets route mémorisés au montage (`_mount_plugin_router`), plus — pour
        les versions où les routes exposent un `path` — celles dont le chemin est
        exactement le préfixe du plugin ou en dessous (`/plugins/shop` ne doit
        pas emporter `/plugins/shop2`). Utilisé au unload/disable et en première
        étape du remount lors d'un reload.
        """
        app = self._app
        if app is None:
            return

        prefix = self._config.app.plugin_prefix or "/plugins"
        plugin_prefix = f"{prefix}/{plugin_name}"
        tracked = {id(r) for r in self._plugin_routes.pop(plugin_name, [])}

        def belongs(route) -> bool:
            if id(route) in tracked:
                return True
            path = getattr(route, "path", None)
            return isinstance(path, str) and (
                path == plugin_prefix or path.startswith(plugin_prefix + "/")
            )

        # `app.routes` est une propriété sans setter (Starlette) : on modifie la
        # liste du router en place.
        app.router.routes[:] = [r for r in app.router.routes if not belongs(r)]
        mark_changed = getattr(app.router, "_mark_routes_changed", None)
        if callable(mark_changed):  # invalide le cache de routes de FastAPI ≥ 0.14x
            mark_changed()
        app.openapi_schema = None  # force regen du schéma OpenAPI

    def _remount_plugin_router(self, plugin_name: str) -> None:
        """Re-monte les routes FastAPI d'un plugin après un hot-reload."""
        app = self._app
        if app is None or self.plugins is None:
            return

        self._unmount_plugin_router(plugin_name)

        prefix = self._config.app.plugin_prefix or "/plugins"

        # Récupère le nouveau router depuis le handler rechargé
        try:
            handler = self.plugins._loader.get(plugin_name)
        except KeyError:
            return

        plugin_router = getattr(handler, "plugin_router", None)
        if plugin_router is None:
            return

        mounted_prefix = self._mount_plugin_router(
            app,
            plugin_name,
            plugin_router,
            prefix,
            self._config.app.plugin_tags or [],
        )

        n_routes = len(getattr(plugin_router, "routes", []))
        self._logger.info(
            "plugin routes remounted after reload",
            plugin=plugin_name,
            routes=n_routes,
            prefix=mounted_prefix,
        )

    def _attach_router(
        self,
        app,
        prefix: str | None = None,
        tags: list[str] | None = None,
    ) -> None:
        from .kernel.api.router import build_router

        # 1. Router système xcore (status, reload, load, unload)
        system_router, api_key_depends = build_router(
            supervisor=self.plugins,
            secret_key=self._config.app.secret_key,
            server_key=self._config.app.server_key,
            admin_key=self._config.app.admin_key,
            prefix=self._config.app.plugin_prefix,
            health_checker=self.health,
            metrics_registry=self.metrics,
            tenancy_enabled=self._config.tenancy.enabled,
            fast_call_route=self._config.app.fast_call_route,
            tags=(self._config.app.plugin_tags or []) + (tags or []),
        )
        app.include_router(system_router)

        # 2. Routers custom des plugins Trusted (get_router())
        plugin_routers = self.plugins.collect_plugin_routers()
        for plugin_name, plugin_router in plugin_routers:
            # Monte sous /plugins/<plugin_name>/ + le prefix du router du plugin
            mounted_prefix = self._mount_plugin_router(
                app,
                plugin_name,
                plugin_router,
                prefix or self._config.app.plugin_prefix or "/plugins",
                (self._config.app.plugin_tags or []) + (tags or []),
            )
            n_routes = len(getattr(plugin_router, "routes", []))
            self._logger.info(
                "plugin routes mounted",
                plugin=plugin_name,
                routes=n_routes,
                prefix=mounted_prefix,
            )

        for middleware in self.plugins.collect_app_state():
            if middleware:
                states = middleware.get("states")
                for key, value in states.items():
                    app.state.__setattr__(
                        key=f"{middleware['name']}_{key}", value=value
                    )
                    self._logger.info(
                        "app state updated",
                        plugin=middleware["name"],
                        key=f"{middleware['name']}_{key}",
                    )

        # Endpoint /metrics Prometheus (seulement si backend=prometheus)
        if (
            getattr(self._config.observability.metrics, "backend", "memory")
            == "prometheus"
        ):
            with contextlib.suppress(ImportError):
                from fastapi import APIRouter as _AR
                from fastapi import Depends, Response
                from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

                _metrics_router = _AR(
                    dependencies=[Depends(api_key_depends)], tags=["Metrics"]
                )

                @_metrics_router.get("/metrics")
                async def prometheus_metrics():
                    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

                app.include_router(_metrics_router)
        app.openapi_schema = None  # force la regen du schéma OpenAPI

    def _validate_secret_keys(self) -> None:
        """
        Bloque le démarrage en production si les clés secrètes sont celles
        par défaut.
        """
        if self._config.app.env != "production":
            return
        default_key = b"change-me-in-production"
        if (
            self._config.app.secret_key == default_key
            or self._config.app.server_key == default_key
        ):
            raise RuntimeError(
                "SECRET_KEY default detected in production! "
                "Configure app.secret_key in your xcore.yaml"
            )
        if self._config.plugins.secret_key == default_key:
            raise RuntimeError(
                "PLUGIN_SECRET_KEY default detected in production! "
                "Configure plugins.secret_key in your xcore.yaml"
            )

    def __repr__(self) -> str:
        status = "booted" if self._booted else "idle"
        return f"<Xcore [{status}] v{__version__}>"
