"""
http_middleware.py — Middleware ASGI d'extraction du contexte de trace W3C.

Lit le header `traceparent` (et `tracestate`) de chaque requête HTTP entrante
et l'attache comme contexte OpenTelemetry actif le temps de la requête, pour
que tout span ouvert plus loin dans la pile (TracingMiddleware du pipeline
plugin, hop IPC vers un sandbox…) soit corrélé au bon trace_id plutôt que
d'en démarrer un nouveau. Sans header entrant (client non instrumenté), le
contexte extrait est vide — comportement inchangé, un nouveau trace démarre.

Middleware ASGI PUR, pas un `BaseHTTPMiddleware` : ce dernier crée un groupe de
tâches et des flux mémoire à chaque requête pour faire tourner l'application
dans une tâche fille. Avec `TenantMiddleware`, les deux représentaient ~70 % du
temps d'une requête vers un plugin (mesuré). Ici l'application est simplement
appelée dans la même tâche.
"""

from __future__ import annotations

from opentelemetry import context as otel_context

from .tracing import extract_trace_context

# Headers lus par les propagateurs W3C (trace context + baggage). Sans aucun
# d'eux l'extraction rend le contexte courant tel quel : l'attacher puis le
# détacher ne changerait rien, on s'en passe.
_TRACE_HEADERS = frozenset({b"traceparent", b"tracestate", b"baggage"})


class TraceContextMiddleware:
    """Extrait le traceparent entrant et l'attache comme contexte OTel actif."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers") or ()
        if not any(name in _TRACE_HEADERS for name, _ in headers):
            await self.app(scope, receive, send)
            return

        carrier = {
            name.decode("latin-1"): value.decode("latin-1") for name, value in headers
        }
        token = otel_context.attach(extract_trace_context(carrier))
        try:
            await self.app(scope, receive, send)
        finally:
            otel_context.detach(token)
