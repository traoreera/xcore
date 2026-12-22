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

        if self._metrics:
            self._counter("plugin_calls_total", plugin_name, action).inc()

        if self._tracer:
            with self._tracer.span(f"{plugin_name}.{action}") as span:
                span.set_attribute("plugin", plugin_name)
                span.set_attribute("action", action)
                result = await next_call(
                    plugin_name, action, payload, handler, **kwargs
                )
                if isinstance(result, dict) and result.get("status") == "error":
                    span.set_status("error")
                    if self._metrics:
                        self._counter("plugin_errors_total", plugin_name, action).inc()
        else:
            result = await next_call(plugin_name, action, payload, handler, **kwargs)
            if isinstance(result, dict) and result.get("status") == "error":
                if self._metrics:
                    self._counter("plugin_errors_total", plugin_name, action).inc()

        elapsed = time.monotonic() - t0
        if self._metrics:
            self._h_lat.observe(elapsed)

        return result
