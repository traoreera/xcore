"""
tracing.py — Middleware de tracing (OpenTelemetry) pour les appels de plugins.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from xcore.kernel.observability import get_logger

from .middleware import Middleware

logger = get_logger("xcore.runtime.middleware.tracing")


class TracingMiddleware(Middleware):
    """
    Middleware gérant le tracing et l'observabilité (OpenTelemetry, Metrics).
    Encapsule chaque appel dans un Span si un traceur est disponible.
    """

    # Plafond du cache de compteurs : `action` vient de l'appelant, donc d'une
    # entrée potentiellement arbitraire. Au-delà, le cache est vidé et se
    # reconstruit — le registre de métriques, lui, garde ses compteurs.
    _MAX_CACHED_COUNTERS = 4096

    def __init__(self, tracer=None, metrics=None):
        self._tracer = tracer
        self._metrics = metrics
        self._counters: dict[tuple[str, str, str], Any] = {}
        if self._metrics:
            self._h_lat = self._metrics.histogram("plugin_latency_seconds")

    def _counter(self, name: str, plugin_name: str, action: str):
        """
        Compteur `name{plugin, action}`, gardé en cache.

        Passer par le registre à chaque appel construisait un dict de labels
        puis une clé `f"{name}:{labels}"` avant de retrouver un compteur déjà
        créé : deux allocations et un formatage par appel de plugin, pour
        obtenir le même objet que la fois précédente.
        """
        key = (name, plugin_name, action)
        counter = self._counters.get(key)
        if counter is None:
            if len(self._counters) >= self._MAX_CACHED_COUNTERS:
                self._counters.clear()
            counter = self._metrics.counter(
                name, labels={"plugin": plugin_name, "action": action}
            )
            self._counters[key] = counter
        return counter

    # ── Briques de l'étage, partagées avec le chemin d'appel fusionné ─────────

    def count_call(self, plugin_name: str, action: str) -> None:
        if self._metrics:
            self._counter("plugin_calls_total", plugin_name, action).inc()

    def open_span(self, plugin_name: str, action: str):
        """Le span de l'appel, à utiliser avec `with` — None sans traceur."""
        if not self._tracer:
            return None
        return self._tracer.span(
            f"{plugin_name}.{action}", plugin=plugin_name, action=action
        )

    def mark_error(self, span, plugin_name: str, action: str) -> None:
        """L'appel a rendu une erreur : le span (s'il y en a un) et le compteur."""
        if span is not None:
            span.set_status("error")
        if self._metrics:
            self._counter("plugin_errors_total", plugin_name, action).inc()

    def observe(self, elapsed: float) -> None:
        if self._metrics:
            self._h_lat.observe(elapsed)

    async def __call__(
        self,
        plugin_name: str,
        action: str,
        payload: dict,
        next_call: Callable,
        handler,
        **kwargs,
    ) -> dict:
        t0 = time.monotonic()
        self.count_call(plugin_name, action)

        scope = self.open_span(plugin_name, action)
        if scope is not None:
            with scope as span:
                result = await next_call(
                    plugin_name, action, payload, handler, **kwargs
                )
                if isinstance(result, dict) and result.get("status") == "error":
                    self.mark_error(span, plugin_name, action)
        else:
            result = await next_call(plugin_name, action, payload, handler, **kwargs)
            if isinstance(result, dict) and result.get("status") == "error":
                self.mark_error(None, plugin_name, action)

        self.observe(time.monotonic() - t0)
        return result
