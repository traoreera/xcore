"""
middleware.py — Pipeline de middlewares pour les appels de plugins.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any, Callable, List

logger = logging.getLogger("xcore.runtime.middleware")


class Middleware(ABC):
    """Classe de base pour les middlewares de supervision."""

    @abstractmethod
    async def __call__(
        self,
        plugin_name: str,
        action: str,
        payload: dict,
        next_call: Callable,
        handler: Any,
        **kwargs,
    ) -> dict:
        """Exécute la logique du middleware."""
        ...


class MiddlewarePipeline:
    """Gère une chaîne de middlewares."""

    def __init__(self, middlewares: List[Middleware], final_handler: Callable):
        self._middlewares = list(middlewares)
        self._final_handler = final_handler
        # Incrémentée à chaque modification de la chaîne : quiconque a dérivé
        # quelque chose de cette pipeline sait ainsi si c'est encore valable.
        self._version = 0
        # Compilation de la chaîne au démarrage pour minimiser l'overhead.
        self._compiled_chain = self._compile_pipeline(middlewares, final_handler)

    @property
    def version(self) -> int:
        return self._version

    @property
    def final_handler(self) -> Callable:
        return self._final_handler

    @property
    def final_step(self) -> Callable:
        """Le dernier pas de la chaîne, tel que le reçoit le dernier middleware."""
        return self._final_step

    def _compile_pipeline(
        self, middlewares: List[Middleware], final_handler: Callable
    ) -> Callable:
        """
        Compile la chaîne de middlewares en une série de closures imbriquées.
        Évite de redéfinir la fonction récursive _chain à chaque appel.
        """

        # Les pas sont des fonctions ORDINAIRES qui rendent la coroutine du
        # middleware, pas des coroutines qui l'attendent : un `async def` ici
        # n'ajoutait rien d'autre qu'un cadre de coroutine par étage, soit huit
        # de plus par appel de plugin pour sept middlewares. L'appelant fait
        # `await next_call(...)` dans les deux cas.
        def _final_step(p_name: str, act: str, pay: dict, h: Any, **kw):
            return final_handler(p_name, act, pay, handler=h, **kw)

        self._final_step = _final_step
        current = _final_step
        for mw in reversed(middlewares):

            def _make_step(m: Middleware, next_step: Callable):
                def _step(p_name: str, act: str, pay: dict, h: Any, **kw):
                    return m(p_name, act, pay, next_step, h, **kw)

                return _step

            current = _make_step(mw, current)
        return current

    def add_middleware(self, middleware: Middleware, first: bool = False) -> None:
        """Ajoute dynamiquement un middleware à la pipeline."""
        if first:
            self._middlewares.insert(0, middleware)
        else:
            self._middlewares.append(middleware)
        self._version += 1
        self._compiled_chain = self._compile_pipeline(
            self._middlewares, self._final_handler
        )

    def get_middlewares(self) -> list[Middleware]:
        """Retourne la liste ordonnée des middlewares actifs."""
        return list(self._middlewares)

    async def execute(
        self,
        plugin_name: str,
        action: str,
        payload: dict,
        *,
        handler: Any = None,
        **kwargs,
    ) -> dict:
        """Démarre l'exécution de la chaîne via la version compilée."""
        return await self._compiled_chain(
            plugin_name, action, payload, handler, **kwargs
        )
