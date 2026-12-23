"""
supervisor.py — Orchestrateur haut niveau du système de plugins.

Agrège : PluginLoader + PermissionEngine + rate limiter + retry + routing appels.
C'est lui qu'expose Xcore via xcore.plugins.
"""

from __future__ import annotations

import contextlib
import time
from collections import deque
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..context import KernelContext

from ..api.auth import _current_principal
from ..observability import get_logger
from ..permissions.engine import PermissionEngine
from ..sandbox.limits import RateLimiterRegistry
from ..tenancy.services import _current_tenant_id
from .fused_call import FusedCallPath
from .loader import PluginLoader
from .middlewares import (
    ActionPermissionMiddleware,
    AuthResolverMiddleware,
    Middleware,
    MiddlewarePipeline,
    MiddlewareRegistry,
    PermissionMiddleware,
    RateLimitMiddleware,
    RetryMiddleware,
    TracingMiddleware,
)

logger = get_logger("xcore.runtime.supervisor")


class PluginSupervisor:
    """
    Interface haut niveau pour interagir avec les plugins.

    Usage:
        ctx = KernelContext(config, services, events, hooks, registry)
        supervisor = PluginSupervisor(ctx)
        await supervisor.boot()

        result = await supervisor.call("my_plugin", "ping", {})
        await supervisor.reload("my_plugin")
        status = supervisor.status()
        await supervisor.shutdown()
    """

    def __init__(self, ctx: "KernelContext") -> None:
        self._ctx = ctx
        self._config = ctx.config
        self._services = ctx.services
        self._events = ctx.events
        self._hooks = ctx.hooks
        self._registry = ctx.registry
        self._metrics = ctx.metrics
        self._tracer = ctx.tracer
        self._health = ctx.health

        self._rate = RateLimiterRegistry()
        self._permissions = PermissionEngine(events=self._events)

        # Supervision des appels IPC — même pattern que PermissionEngine._audit_log :
        # un journal borné pour voir QUI a appelé QUOI, quand, avec quel résultat.
        self._ipc_audit: deque[tuple] = deque(maxlen=100_000)
        self._ipc_stats: dict[str, dict] = {}

        self._loader: PluginLoader | None = None
        self._pipeline: MiddlewarePipeline | None = None
        # Chemin d'appel fusionné, construit au boot si la chaîne est celle
        # d'origine (voir fused_call.py). None = chaîne générique.
        self._fused: FusedCallPath | None = None

        self._middleware_registry = MiddlewareRegistry()
        self._setup_default_middlewares()

    def _setup_default_middlewares(self) -> None:
        """Registers default middleware factories."""
        self._middleware_registry.register(
            "tracing",
            lambda ctx: TracingMiddleware(ctx.get("tracer"), ctx.get("metrics")),
        )
        self._middleware_registry.register(
            "rate_limit", lambda ctx: RateLimitMiddleware(ctx.get("rate"))
        )
        self._middleware_registry.register(
            "auth_resolver", lambda ctx: AuthResolverMiddleware()
        )
        self._middleware_registry.register(
            "action_permissions", lambda ctx: ActionPermissionMiddleware()
        )
        self._middleware_registry.register(
            "permissions", lambda ctx: PermissionMiddleware(ctx.get("permissions"))
        )
        self._middleware_registry.register("retry", lambda _: RetryMiddleware())

    # supervisor.py — boot()

    async def boot(self) -> None:
        if self._events:
            self._events.subscribe(
                "plugin.*.services_registered", self._on_plugin_services_registered
            )

        self._loader = PluginLoader(
            ctx=self._ctx,
            caller=lambda name, action, payload, **kw: self.call(
                name, action, payload, **kw
            ),
            # tenant_id injecté à chaque appel via kwargs — voir _dispatch
        )

        # ── 1. Pipeline initialisée AVANT load_all ─────────────
        from .middlewares.ipc_auth import IPCAuthMiddleware

        mw_context = {
            "tracer": self._tracer,
            "metrics": self._metrics,
            "rate": self._rate,
            "permissions": self._permissions,
        }
        self._pipeline = self._middleware_registry.create_pipeline(
            names=[
                "tracing",
                "rate_limit",
                "auth_resolver",
                "action_permissions",
                "permissions",
                "retry",
            ],
            context=mw_context,
            final_handler=self._dispatch,
        )
        # IPC auth en premier : bloque avant tout le reste
        tenancy = getattr(self._config, "tenancy", None)
        enforce_ipc = bool(tenancy and tenancy.enabled and tenancy.enforce_ipc)
        self._pipeline.add_middleware(
            IPCAuthMiddleware(
                self._loader,
                enforce=enforce_ipc,
            ),
            first=True,
        )
        if getattr(self._config, "fused_call_path", True) is not False:
            self._fused = FusedCallPath.build(self, self._pipeline)

        # ── 2. KernelHandler enregistré AVANT load_all ─────────
        from ..sandbox.limits import RateLimitConfig
        from .kernel_handler import KernelHandler

        self._loader._handlers["xcore"] = KernelHandler(self._ctx, self)
        self._permissions.grant_all("xcore")
        self._rate.register("xcore", RateLimitConfig(calls=10_000, period_seconds=60))

        # ── 3. Chargement des plugins (peuvent appeler xcore.*) ─
        report = await self._loader.load_all()

        # ── 4. Chargement explicite des configs (fix race condition) ──
        # Les handlers réactifs existent toujours pour les load/reload individuels,
        # mais ici on garantit que tout est prêt avant la fin du boot.
        loaded_names = report.get("loaded", [])
        if enforce_ipc:
            self._warn_plugins_without_allowed_callers(loaded_names)
        if loaded_names:
            self._load_permissions(loaded_names)
            self._register_rate_limits(loaded_names)

        # ── 5. Enregistrement services noyau (inchangé) ─────────
        if self._registry:
            for name, svc in self._services.as_dict().items():
                # Les plugins viennent de propager leurs services exportés dans
                # ce même dict : ils restent la propriété du plugin. Les marquer
                # « kernel » (protégés) empêchait ensuite le reload du plugin qui
                # les exporte (« Impossible d'écraser le service protégé »).
                owner = self._registry.service_owner(name)
                if owner not in (None, "kernel"):
                    continue
                try:
                    self._registry.register_core_service(name, svc)
                except Exception as e:
                    logger.warning(
                        "core service registration failed", service=name, error=str(e)
                    )

        logger.info(
            "plugins boot complete",
            loaded=len(report["loaded"]),
            failed=len(report["failed"]),
            skipped=len(report["skipped"]),
            disabled=len(report.get("disabled", [])),
        )

        if self._events:
            await self._events.emit("xcore.plugins.booted", {"report": report})

        return self

    def _warn_plugins_without_allowed_callers(self, plugin_names: list[str]) -> None:
        """enforce_ipc est deny-by-default : signale les plugins injoignables en IPC."""
        closed = [
            n
            for n in plugin_names
            if not getattr(self._loader.get_manifest(n), "allowed_callers", None)
        ]
        if closed:
            logger.warning(
                "enforce_ipc actif : ces plugins n'ont pas d'allowed_callers, "
                "tout appel IPC entrant sera refusé (ipc_denied)",
                plugins=sorted(closed),
            )

    def _register_rate_limits(self, plugin_names: list[str]) -> None:
        """Enregistre les rate limits de chaque plugin dans le RateLimiterRegistry."""
        from ..sandbox.limits import RateLimitConfig as LimitsRateLimitConfig

        for name in plugin_names:
            try:
                handler = self._loader.get(name)
                manifest = getattr(handler, "manifest", None)
                if manifest and hasattr(manifest, "resources"):
                    rl = manifest.resources.rate_limit
                    config = LimitsRateLimitConfig(
                        calls=rl.calls,
                        period_seconds=rl.period_seconds,
                    )
                    self._rate.register(name, config)
                    logger.debug(
                        "rate limit registered",
                        plugin=name,
                        calls=rl.calls,
                        period_s=rl.period_seconds,
                    )
            except Exception as e:
                logger.error(
                    "erreur enregistrement rate limit", plugin=name, erreur=str(e)
                )

    async def _on_plugin_services_registered(self, event) -> None:
        """Handler réactif appelé quand un plugin a enregistré ses services."""
        plugin_name = event.data.get("plugin")
        if not plugin_name:
            return

        logger.debug("reactive configuration triggered", plugin=plugin_name)

        # 1. Chargement des permissions
        self._load_permissions([plugin_name])

        # 2. Enregistrement des rate limits
        self._register_rate_limits([plugin_name])

        # 3. Enregistrement dans le registry si disponible
        if self._registry and self._loader:
            with contextlib.suppress(KeyError):
                self._registry.register(plugin_name, self._loader.get(plugin_name))

    def _load_permissions(self, plugin_names: list[str]) -> None:
        """Charge les policies de chaque plugin dans le PermissionEngine."""
        for name in plugin_names:
            try:
                handler = self._loader.get(name)
                manifest = getattr(handler, "manifest", None)
                raw_permissions = getattr(manifest, "permissions", None)
                self._permissions.load_from_manifest(name, raw_permissions)
                logger.debug("permissions loaded", plugin=name)
            except Exception as e:
                logger.error("permissions load error", plugin=name, error=str(e))
                # Fail-closed : si on ne peut pas charger, deny all
                self._permissions.load_from_manifest(name, None)

    # ── Appel ─────────────────────────────────────────────────

    async def call(
        self,
        plugin_name,
        action,
        payload,
        *,
        resource=None,
        caller=None,
        tenant_id: str = "default",
        token: str | None = None,
        principal: dict | None = None,
    ) -> dict:
        """
        Appelle une action sur un plugin via la pipeline de middlewares.
        caller=None     → appel HTTP direct (non IPC)
        caller="crm"    → appel IPC depuis le plugin "crm"
        tenant_id       → identifiant du tenant courant
        token           → token brut (ex: extrait d'une requête HTTP entrante),
                          résolu en `principal` par AuthResolverMiddleware via
                          l'AuthBackend enregistré.
        principal       → AuthPayload déjà résolu (ex: propagé depuis l'appel
                          parent par TrustedBase.call_plugin()) — prioritaire
                          sur `token`, pas de nouvelle résolution.
        """
        if self._loader is None or self._pipeline is None:
            return self._err("Supervisor non démarré", "not_ready")

        if not self._loader.has(plugin_name):
            result = self._err(f"Plugin '{plugin_name}' introuvable", "not_found")
            self._audit_ipc_call(plugin_name, action, caller, tenant_id, result, 0.0)
            return result

        handler = self._loader.get(plugin_name)

        t0 = time.monotonic()
        pipeline = self._pipeline
        fused = self._fused
        if fused is not None and fused.matches(pipeline):
            # La chaîne est celle d'origine : mêmes étages, une seule coroutine.
            result = await fused.call(
                plugin_name,
                action,
                payload,
                handler,
                resource,
                caller,
                tenant_id,
                token,
                principal,
            )
        else:
            result = await pipeline.execute(
                plugin_name,
                action,
                payload,
                handler=handler,
                resource=resource,
                caller=caller,
                tenant_id=tenant_id,
                token=token,
                principal=principal,
            )
        duration_ms = (time.monotonic() - t0) * 1000
        self._audit_ipc_call(
            plugin_name, action, caller, tenant_id, result, duration_ms
        )
        return result

    def _audit_ipc_call(
        self,
        plugin_name: str,
        action: str,
        caller: str | None,
        tenant_id: str,
        result: dict,
        duration_ms: float,
    ) -> None:
        """Journalise chaque appel IPC — qui a appelé quoi, quand, avec quel résultat."""
        if isinstance(result, dict):
            status = result.get("status", "ok")
            code = result.get("code")
        else:
            status, code = "ok", None
        # Un tuple, dans l'ordre de `_IPC_AUDIT_FIELDS` : l'entrée est écrite à
        # chaque appel et presque jamais lue. `ipc_audit()` la remet en forme de
        # dict à la lecture ; le journal (100 000 entrées) pèse trois fois moins.
        self._ipc_audit.append(
            (
                plugin_name,
                action,
                caller,
                tenant_id,
                status,
                code,
                duration_ms,
                time.time(),
            )
        )

        # `get` puis création : `setdefault(k, {...})` construisait le dict par
        # défaut à CHAQUE appel, y compris quand l'entrée existait déjà.
        stats = self._ipc_stats.get(plugin_name)
        if stats is None:
            stats = self._ipc_stats[plugin_name] = {
                "calls": 0,
                "errors": 0,
                "total_duration_ms": 0.0,
            }
        stats["calls"] += 1
        stats["total_duration_ms"] += duration_ms
        if status == "error":
            stats["errors"] += 1

    def _dispatch(
        self, plugin_name: str, action: str, payload: dict, handler, **kwargs
    ):
        """
        Dernière étape du pipeline : exécution réelle.

        Fonction ordinaire qui rend la coroutine de `_dispatch_to` — pas de
        cadre de coroutine intermédiaire, l'appelant l'attend de la même façon.
        """
        if handler is None:
            handler = self._loader.get(plugin_name)

        tenancy = getattr(self._ctx.config, "tenancy", None)
        # `get(clé, défaut)` et non « None → défaut » : un tenant_id explicitement
        # None (route publique sans jeton) doit rester None, jamais retomber sur
        # le tenant par défaut.
        tenant_id = kwargs.get(
            "tenant_id", getattr(tenancy, "default_tenant", "default")
        )
        return self._dispatch_to(
            handler, action, payload, tenant_id, kwargs.get("principal")
        )

    async def _dispatch_to(
        self, handler, action: str, payload: dict, tenant_id, principal
    ) -> dict:
        """Appelle `handler` avec le principal et le tenant de l'appel en cours."""
        tenancy = getattr(self._ctx.config, "tenancy", None)

        # Même pattern que le ContextVar tenant : posé une fois ici pour l'appel
        # en cours, lu par get_current_principal() dans le plugin — jamais de
        # mutation d'un objet PluginContext partagé entre requêtes concurrentes.
        principal_token = _current_principal.set(principal)
        try:
            # Les services du plugin sont déjà wrappés (TenantAwareDB/Cache) au
            # chargement. On positionne uniquement le ContextVar pour que les
            # wrappers lisent le bon tenant. Chaque tâche asyncio a sa propre
            # valeur — pas de mutation d'état partagé.
            if tenancy is not None and tenancy.enabled:
                tenant_token = _current_tenant_id.set(tenant_id)
                try:
                    return await handler.call(action, payload)
                finally:
                    _current_tenant_id.reset(tenant_token)

            return await handler.call(action, payload)
        finally:
            _current_principal.reset(principal_token)

    # ── Gestion dynamique ─────────────────────────────────────

    def register_middleware(self, middleware: Middleware, first: bool = False) -> None:
        """
        Enregistre dynamiquement un middleware dans la pipeline.

        Si first=True, le middleware est placé en début de chaîne
        (exécuté avant les autres).
        """
        if self._pipeline is None:
            raise RuntimeError(
                "Le pipeline n'est pas encore initialisé. Appelez boot() d'abord."
            )
        self._pipeline.add_middleware(middleware, first=first)
        # La chaîne n'est plus celle d'origine : retour à la chaîne générique.
        self._fused = None
        logger.info(
            "middleware registered dynamically",
            middleware=middleware.__class__.__name__,
        )

    def get_active_middlewares(self) -> list[Middleware]:
        """Retourne la liste des middlewares actifs dans la pipeline."""
        return [] if self._pipeline is None else self._pipeline.get_middlewares()

    async def load(self, plugin_name: str) -> None:
        if self._loader:
            await self._loader.load(plugin_name)
            self._load_permissions([plugin_name])
            self._register_rate_limits([plugin_name])

    async def reload(self, plugin_name: str) -> None:
        if self._loader:
            await self._loader.reload(plugin_name)
            # Rechargement des permissions après reload (le manifeste peut avoir changé)
            self._load_permissions([plugin_name])
            if self._events:
                await self._events.emit(f"plugin.{plugin_name}.reloaded", {})

    async def unload(self, plugin_name: str) -> None:
        if self._loader:
            await self._loader.unload(plugin_name)
            if self._events:
                await self._events.emit(f"plugin.{plugin_name}.unloaded", {})

    # ── Table de vérité actif/inactif ──────────────────────────

    async def enable(self, plugin_name: str) -> None:
        """
        Active un plugin de façon persistante : il sera aussi chargé aux
        prochains redémarrages. Le charge immédiatement s'il ne l'est pas déjà.
        """
        if self._loader is None:
            raise RuntimeError("Le superviseur n'est pas encore démarré.")
        self._loader.state_store.set_enabled(plugin_name, True)
        if not self._loader.has(plugin_name):
            await self.load(plugin_name)

    async def disable(self, plugin_name: str, reason: str | None = None) -> None:
        """
        Désactive un plugin de façon persistante : il ne sera plus chargé aux
        prochains redémarrages. Le décharge immédiatement s'il est chargé
        (ramasse-miette forcé via LifecycleManager._do_unload).
        """
        if self._loader is None:
            raise RuntimeError("Le superviseur n'est pas encore démarré.")
        self._loader.state_store.set_enabled(plugin_name, False, reason=reason)
        if self._loader.has(plugin_name):
            await self.unload(plugin_name)

    def registry_table(self) -> list[dict]:
        """
        Table de vérité complète : tous les plugins présents sur disque, avec
        leur flag persisté (enabled) et leur état live (ready/unloaded/...).
        Contrairement à status(), inclut aussi les plugins désactivés ou
        jamais chargés — la vraie vue « centre de contrôle ».
        """
        if self._loader is None:
            return []

        live_status = {s["name"]: s for s in self._loader.status()}
        persisted = self._loader.state_store.all()

        rows = []
        for name in self._loader.discover_names():
            live = live_status.get(name)
            rows.append(
                {
                    "name": name,
                    "enabled": self._loader.state_store.is_enabled(name),
                    "state": live["state"] if live else "not_loaded",
                    "mode": live.get("mode") if live else None,
                    "loaded": live is not None,
                    "reason": persisted.get(name, {}).get("reason"),
                }
            )
        return rows

    # ── Observabilité ─────────────────────────────────────────

    def status(self) -> dict:
        if self._loader is None:
            return {"plugins": [], "count": 0}
        items = self._loader.status()
        return {"plugins": items, "count": len(items)}

    def list_plugins(self) -> list[str]:
        return self._loader.all_names() if self._loader else []

    def collect_plugin_routers(self) -> list[tuple[str, Any]]:
        return self._loader.collect_plugin_routers() if self._loader else []

    def collect_app_state(self) -> list[Any]:
        return self._loader.collect_app_state() if self._loader else []

    def permissions_status(self) -> dict:
        """Expose l'état du moteur de permissions (audit log + policies)."""
        return self._permissions.status()

    def permissions_audit(
        self, plugin_name: str | None = None, limit: int = 100
    ) -> list[dict]:
        """Retourne le journal d'audit des permissions."""
        return self._permissions.audit_log(plugin_name, limit)

    def ipc_audit(self, plugin_name: str | None = None, limit: int = 100) -> list[dict]:
        """
        Journal des appels IPC — qui a appelé quoi, quand, avec quel résultat.
        Même pattern que permissions_audit(), le plus récent en dernier.
        """
        from itertools import islice

        it = reversed(self._ipc_audit)
        if plugin_name:
            it = (e for e in it if e[0] == plugin_name)
        entries = list(islice(it, limit))
        entries.reverse()
        return [
            {
                "plugin": plugin,
                "action": action,
                "caller": caller,
                "tenant_id": tenant_id,
                "status": status,
                "code": code,
                "duration_ms": round(duration_ms, 2),
                "timestamp": timestamp,
            }
            for (
                plugin,
                action,
                caller,
                tenant_id,
                status,
                code,
                duration_ms,
                timestamp,
            ) in entries
        ]

    def ipc_stats(self) -> dict:
        """Statistiques agrégées par plugin : appels, erreurs, latence moyenne."""
        return {
            "entries": len(self._ipc_audit),
            "by_plugin": {
                name: {
                    "calls": s["calls"],
                    "errors": s["errors"],
                    "avg_duration_ms": (
                        round(s["total_duration_ms"] / s["calls"], 2)
                        if s["calls"]
                        else 0.0
                    ),
                }
                for name, s in self._ipc_stats.items()
            },
        }

    def events_activity(self, event_name: str | None = None, limit: int = 100) -> dict:
        """Activité récente + métriques de l'EventBus (ctx.events)."""
        if self._events is None:
            return {"recent": [], "stats": {}}
        return {
            "recent": self._events.recent_emissions(event_name, limit),
            "stats": self._events.stats(event_name),
        }

    def hooks_activity(self, event_name: str | None = None, limit: int = 100) -> dict:
        """Activité récente + métriques du HookManager (ctx.hooks)."""
        if self._hooks is None:
            return {"recent": [], "metrics": {}}
        return {
            "recent": self._hooks.recent_emissions(event_name, limit),
            "metrics": self._hooks.get_metrics(event_name),
        }

    # ── Arrêt ─────────────────────────────────────────────────

    async def shutdown(self) -> None:
        if self._loader:
            await self._loader.shutdown()

    # ── Helpers ───────────────────────────────────────────────

    @staticmethod
    def _err(msg: str, code: str) -> dict:
        return {"status": "error", "msg": msg, "code": code}
