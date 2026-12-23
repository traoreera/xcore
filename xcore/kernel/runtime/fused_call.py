"""
fused_call.py — La chaîne de middlewares intégrée, dans une seule coroutine.

Un appel de plugin traverse sept middlewares puis le dispatch. Écrits comme une
chaîne générique, chaque étage est une coroutine qui reçoit `**kwargs`, les
reconstruit et attend le suivant : huit cadres de coroutine et une quinzaine de
dictionnaires par appel, pour des étages qui font presque tous une seule
vérification avant de passer la main. Mesuré par ablation, cette plomberie
pesait plus que les vérifications elles-mêmes.

`FusedCallPath` exécute les mêmes étages, dans le même ordre, dans UNE
coroutine. Il ne réécrit aucune décision : chaque étage reste porté par son
middleware (`refuse()`, `resolve()`, `policy()`…), qui sert aussi à la chaîne
générique. Seule la plomberie change.

La chaîne générique reste la référence :
  - elle est utilisée dès que la chaîne n'est plus exactement celle d'origine —
    middleware ajouté par `register_middleware`, fabrique remplacée, sous-classe ;
  - `plugins.fused_call_path: false` la force ;
  - un test différentiel compare les deux chemins sur des scénarios aléatoires
    (résultats, exceptions, journaux, métriques, spans, audit).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from .middlewares import (
    ActionPermissionMiddleware,
    AuthResolverMiddleware,
    MiddlewarePipeline,
    PermissionMiddleware,
    RateLimitMiddleware,
    RetryMiddleware,
    TracingMiddleware,
)
from .middlewares.ipc_auth import IPCAuthMiddleware

if TYPE_CHECKING:
    from .supervisor import PluginSupervisor

_monotonic = time.monotonic

# L'ordre et les types EXACTS que ce chemin sait remplacer. Une sous-classe ne
# convient pas : elle peut avoir redéfini `__call__`.
BUILTIN_CHAIN: tuple[type, ...] = (
    IPCAuthMiddleware,
    TracingMiddleware,
    RateLimitMiddleware,
    AuthResolverMiddleware,
    ActionPermissionMiddleware,
    PermissionMiddleware,
    RetryMiddleware,
)


class _NoSpan:
    """Gestionnaire de contexte neutre : aucun traceur n'est branché."""

    __slots__ = ()

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


_NO_SPAN = _NoSpan()


class FusedCallPath:
    """Les sept middlewares intégrés et le dispatch, en une coroutine."""

    __slots__ = (
        "_supervisor",
        "_pipeline",
        "_version",
        "_ipc_auth",
        "_tracing",
        "_rate",
        "_auth",
        "_action_perms",
        "_perms",
        "_retry",
    )

    def __init__(
        self,
        supervisor: "PluginSupervisor",
        pipeline: MiddlewarePipeline,
        middlewares: list[Any],
    ) -> None:
        self._supervisor = supervisor
        self._pipeline = pipeline
        self._version = pipeline.version
        (
            self._ipc_auth,
            self._tracing,
            self._rate,
            self._auth,
            self._action_perms,
            self._perms,
            self._retry,
        ) = middlewares

    @classmethod
    def build(
        cls, supervisor: "PluginSupervisor", pipeline: MiddlewarePipeline
    ) -> "FusedCallPath | None":
        """
        Le chemin fusionné pour `pipeline`, ou None s'il n'est pas exactement la
        chaîne d'origine aboutissant au dispatch du supervisor.
        """
        middlewares = pipeline.get_middlewares()
        if len(middlewares) != len(BUILTIN_CHAIN):
            return None
        for middleware, expected in zip(middlewares, BUILTIN_CHAIN):
            if type(middleware) is not expected:
                return None

        final = pipeline.final_handler
        supervisor_cls = type(supervisor)
        if (
            getattr(final, "__self__", None) is not supervisor
            or getattr(final, "__func__", None) is not supervisor_cls._dispatch
        ):
            # Dispatch remplacé (test, instrumentation) : la chaîne générique
            # l'appellerait, ce chemin non.
            return None
        return cls(supervisor, pipeline, middlewares)

    def matches(self, pipeline: MiddlewarePipeline | None) -> bool:
        """Vrai tant que `pipeline` est celui d'origine et n'a pas été modifié."""
        return pipeline is self._pipeline and pipeline.version == self._version

    async def call(
        self,
        plugin_name: str,
        action: str,
        payload: dict,
        handler: Any,
        resource: str | None,
        caller: str | None,
        tenant_id: str,
        token: str | None,
        principal: dict | None,
    ) -> dict:
        # ── 1. IPCAuth ────────────────────────────────────────────────────
        # Avant le tracing, comme dans la chaîne : un refus IPC n'est ni tracé
        # ni compté dans les métriques.
        if caller is not None:
            refused = self._ipc_auth.refuse(plugin_name, action, caller)
            if refused is not None:
                return refused

        # ── 2. Tracing ────────────────────────────────────────────────────
        tracing = self._tracing
        t0 = _monotonic()
        tracing.count_call(plugin_name, action)
        with tracing.open_span(plugin_name, action) or _NO_SPAN as span:
            # ── 3. RateLimit ──────────────────────────────────────────────
            result = self._rate.refuse(plugin_name)
            if result is None:
                # ── 4. AuthResolver ───────────────────────────────────────
                if principal is None and token is not None:
                    principal = await self._auth.resolve(plugin_name, token)

                # ── 5. ActionPermission ───────────────────────────────────
                result = self._action_perms.refuse(
                    plugin_name, action, handler, principal
                )
                if result is None:
                    # ── 6. Permission ─────────────────────────────────────
                    result = self._perms.refuse(plugin_name, action, resource)
                    if result is None:
                        # ── 7. Retry, puis dispatch ───────────────────────
                        retry = self._retry
                        if retry.policy(handler)[0] == 1:
                            # Une seule tentative, le cas par défaut : ce que
                            # fait la boucle du middleware quand elle ne tourne
                            # qu'une fois, sans la boucle.
                            try:
                                result = await self._supervisor._dispatch_to(
                                    handler, action, payload, tenant_id, principal
                                )
                            except Exception as e:
                                result = retry.exhausted(plugin_name, 1, e)
                            else:
                                if retry.is_transient(result):
                                    result = retry.exhausted(
                                        plugin_name,
                                        1,
                                        Exception(result.get("msg", "Transient error")),
                                    )
                        else:
                            # Plusieurs tentatives (ou zéro) : la boucle du
                            # middleware lui-même, telle quelle, sur le même
                            # dernier pas que la chaîne générique.
                            result = await retry(
                                plugin_name,
                                action,
                                payload,
                                self._pipeline.final_step,
                                handler,
                                resource=resource,
                                tenant_id=tenant_id,
                                principal=principal,
                            )

            if isinstance(result, dict) and result.get("status") == "error":
                tracing.mark_error(span, plugin_name, action)

        tracing.observe(_monotonic() - t0)
        return result
