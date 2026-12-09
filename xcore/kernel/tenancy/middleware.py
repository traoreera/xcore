"""Middleware HTTP qui lie la sélection du tenant au principal authentifié.

Le header et le sous-domaine indiquent le tenant demandé, mais seul le claim
du principal authentifié détermine le tenant effectif.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..api.auth import (
    _current_principal,
    principal_tenant,
    resolve_principal_from_request,
)
from .services import _current_tenant_id, _validate_tenant

if TYPE_CHECKING:
    from ...configurations.sections import TenancyConfig


class TenantMiddleware(BaseHTTPMiddleware):
    """
    Lie le tenant_id de chaque requête HTTP au claim du principal authentifié.

    Configuré via integration.yaml section `tenancy`.
    Si tenancy.enabled=false → tenant_id = default_tenant sur toutes les requêtes,
    sans exiger d'identité.
    """

    def __init__(self, app, config: "TenancyConfig | None" = None) -> None:
        super().__init__(app)
        from ...configurations.sections import TenancyConfig as _TC

        self._cfg = config or _TC()

    async def dispatch(self, request: Request, call_next) -> Response:
        if not self._cfg.enabled:
            request.state.tenant_id = self._cfg.default_tenant
            request.state.principal = None
            request.state.tenant_authenticated = False
            principal_token = _current_principal.set(None)
            try:
                return await call_next(request)
            finally:
                _current_principal.reset(principal_token)

        requested = request.headers.get(self._cfg.header) or (
            self._from_subdomain(request) if self._cfg.subdomain else None
        )
        if requested:
            # Valeur fournie par le client (non authentifiée) : rejet immédiat
            # plutôt qu'une ValueError tardive dans DB/cache/scheduler.
            try:
                _validate_tenant(requested)
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_tenant",
                        "detail": "Identifiant de tenant invalide ou réservé.",
                    },
                )

        try:
            principal = await resolve_principal_from_request(request)
        except Exception:
            return JSONResponse(
                status_code=401,
                content={
                    "error": "authentication_required",
                    "detail": "Authentification requise.",
                },
            )
        if principal is None:
            return JSONResponse(
                status_code=401,
                content={
                    "error": "authentication_required",
                    "detail": "Authentification requise.",
                },
            )

        try:
            bound_tenant = principal_tenant(principal)
        except (AttributeError, TypeError):
            bound_tenant = None
        if bound_tenant is None:
            return JSONResponse(
                status_code=403,
                content={
                    "error": "tenant_claim_required",
                    "detail": "Le principal authentifié doit déclarer un tenant.",
                },
            )
        try:
            _validate_tenant(bound_tenant)
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_tenant",
                    "detail": "Tenant déclaré par le principal invalide.",
                },
            )
        if requested is not None and requested != bound_tenant:
            return JSONResponse(
                status_code=403,
                content={
                    "error": "tenant_mismatch",
                    "detail": "Le tenant demandé ne correspond pas au principal authentifié.",
                },
            )

        request.state.tenant_id = bound_tenant
        request.state.principal = principal
        request.state.tenant_authenticated = True
        tenant_token = _current_tenant_id.set(bound_tenant)
        principal_token = _current_principal.set(principal)
        try:
            return await call_next(request)
        finally:
            _current_principal.reset(principal_token)
            _current_tenant_id.reset(tenant_token)

    @staticmethod
    def _from_subdomain(request: Request) -> str | None:
        host = request.headers.get("host", "")
        parts = host.split(".")
        # acme.myapp.com → ["acme", "myapp", "com"] → "acme"
        # localhost ou myapp.com → pas de sous-domaine
        if len(parts) >= 3:
            return parts[0]
        return None
