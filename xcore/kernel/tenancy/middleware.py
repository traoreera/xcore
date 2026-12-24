"""Middleware HTTP qui lie la sélection du tenant au principal authentifié.

Le header et le sous-domaine indiquent le tenant demandé, mais seul le claim
du principal authentifié détermine le tenant effectif.

Une application a toujours des routes qui ne PEUVENT pas exiger d'identité : la
page de connexion (on n'a pas encore de jeton), les fichiers statiques de son
interface, une URL signée. Elles se déclarent dans `tenancy.public_paths` ; tout
le reste continue d'exiger un principal porteur d'un claim de tenant.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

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


def _replayed_receive(request: Request, receive):
    """
    `receive` à donner à l'application en aval.

    Tant que rien n'a lu le corps, c'est le `receive` d'origine. Si un backend
    d'authentification l'a lu pour extraire son jeton, les messages ASGI sont
    consommés : on rejoue alors le corps mis en cache par `Request`, une fois,
    puis on rend la main au `receive` d'origine (déconnexion du client). C'est
    ce que faisait `BaseHTTPMiddleware` ; sans cache (corps lu en flux), l'aval
    reçoit un corps vide, comme avant.
    """
    if not getattr(request, "_stream_consumed", False):
        return receive

    replayed = False

    async def _receive():
        nonlocal replayed
        if not replayed:
            replayed = True
            return {
                "type": "http.request",
                "body": getattr(request, "_body", b""),
                "more_body": False,
            }
        return await receive()

    return _receive


def path_is_public(path: str, patterns: "tuple[str, ...] | list[str]") -> bool:
    """Ce chemin de requête est-il couvert par un motif de `tenancy.public_paths` ?

    Les motifs sont validés au chargement (`public_path_problem`) : chemin absolu, pas de « .. », étoile seulement
    en fin de motif. Il reste à se défendre du CHEMIN DE LA REQUÊTE, qui vient du client : le serveur ASGI le rend
    déjà décodé, si bien que « /desk/..%2f..%2fadmin » arrive en « /desk/../../admin » — il commence par « /desk/ »
    et serait donc reconnu public alors que le routage l'enverrait ailleurs. Un chemin qui contient un segment « .. »
    n'est donc jamais public, quel que soit le motif.
    """
    if not patterns or ".." in path.split("/"):
        return False
    for pattern in patterns:
        if pattern.endswith("/*"):
            # `/desk/*` couvre `/desk` et tout ce qui est dessous, jamais `/desktop`.
            if path == pattern[:-2] or path.startswith(pattern[:-1]):
                return True
        elif path == pattern:
            return True
    return False


# Rendu par `call_next` quand l'application en aval a déjà envoyé sa réponse :
# `__call__` n'a alors plus rien à émettre.
_ALREADY_SENT = object()


class TenantMiddleware:
    """
    Lie le tenant_id de chaque requête HTTP au claim du principal authentifié.

    Configuré via integration.yaml section `tenancy`.
    Si tenancy.enabled=false → tenant_id = default_tenant sur toutes les requêtes,
    sans exiger d'identité.

    Middleware ASGI PUR, pas un `BaseHTTPMiddleware` : ce dernier crée un groupe
    de tâches et des flux mémoire à chaque requête pour faire tourner
    l'application dans une tâche fille. Avec `TraceContextMiddleware`, les deux
    représentaient ~70 % du temps d'une requête vers un plugin (mesuré). Toute
    la DÉCISION reste dans `dispatch()`, inchangée ; `__call__` ne fait que la
    brancher sur ASGI.
    """

    def __init__(self, app, config: "TenancyConfig | None" = None) -> None:
        self.app = app
        from ...configurations.sections import TenancyConfig as _TC

        self._cfg = config or _TC()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)

        async def call_next(_request: Request):
            await self.app(scope, _replayed_receive(request, receive), send)
            return _ALREADY_SENT

        response = await self.dispatch(request, call_next)
        if response is not _ALREADY_SENT:
            # Refus prononcé ici (400/401/403) : l'application n'a pas été appelée.
            await response(scope, receive, send)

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

        public = path_is_public(request.url.path, self._cfg.public_paths)

        try:
            principal = await resolve_principal_from_request(request)
        except Exception:
            # Un jeton illisible sur une route publique n'est pas une faute : la route n'en demandait pas.
            if public:
                principal = None
            else:
                return JSONResponse(
                    status_code=401,
                    content={
                        "error": "authentication_required",
                        "detail": "Authentification requise.",
                    },
                )
        if principal is None and not public:
            return JSONResponse(
                status_code=401,
                content={
                    "error": "authentication_required",
                    "detail": "Authentification requise.",
                },
            )

        try:
            bound_tenant = principal_tenant(principal, self._cfg.tenant_claim)
        except (AttributeError, TypeError):
            bound_tenant = None
        if bound_tenant is None and not public:
            return JSONResponse(
                status_code=403,
                content={
                    "error": "tenant_claim_required",
                    "detail": "Le principal authentifié doit déclarer un tenant.",
                },
            )
        if bound_tenant is None:
            # Route publique sans identité utilisable : la requête passe, SANS tenant. `tenant_authenticated` est
            # faux et `tenant_id` vaut None — à la route de décider ce qu'elle sert. On ne retombe pas sur
            # `default_tenant` : ce serait servir les données d'une organisation à un appel anonyme.
            request.state.tenant_id = None
            request.state.principal = None
            request.state.tenant_authenticated = False
            principal_token = _current_principal.set(None)
            try:
                return await call_next(request)
            finally:
                _current_principal.reset(principal_token)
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
