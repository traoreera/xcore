"""
——— Router FastAPI unique pour tous les plugins.
Construit dynamiquement à partir du PluginSupervisor.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from ..observability import MetricsRegistry, HealthChecker

from fastapi import APIRouter, Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field


class CallRequest(BaseModel):
    """call request body."""

    payload: dict[str, Any] = Field(default_factory=dict)


class DisableRequest(BaseModel):
    """optional body for POST /{plugin_name}/disable."""

    reason: Optional[str] = None


class CallResponse(BaseModel):
    status: str
    plugin: str
    action: str
    result: dict[str, Any]


# =========================
# Security
# =========================

_api_key_header = APIKeyHeader(
    name="X-Plugin-Key",
    auto_error=False,
)


def _hash_key(
    key: Optional[str | bytes],
    server_key: Optional[str | bytes],
    server_key_iterations: int = 100000,
) -> bytes:
    """
    Dérivation PBKDF2 d'une clé. N'est PLUS utilisée pour vérifier les requêtes
    (voir `_key_digest`) ; conservée pour le code qui l'importe.
    """

    if key is None:
        key_bytes = b""
    elif isinstance(key, bytes):
        key_bytes = key
    else:
        key_bytes = key.encode("utf-8")

    if server_key is None:
        raise ValueError("server_key cannot be None")

    if isinstance(server_key, str):
        server_key = server_key.encode("utf-8")
    return hashlib.pbkdf2_hmac(
        hash_name="sha256",
        password=key_bytes,
        salt=server_key,
        iterations=server_key_iterations,
    )


def _key_digest(key: Optional[str | bytes], server_key: Optional[str | bytes]) -> bytes:
    """
    Empreinte HMAC-SHA256 d'une clé d'API, de longueur fixe, pour une
    comparaison à temps constant.

    Pas de dérivation lente ici : PBKDF2 protège un secret FAIBLE dont seule
    l'empreinte est stockée. La clé attendue, elle, est en clair dans la
    configuration du serveur — la dériver à chaque requête ne protégeait rien et
    coûtait ~15 ms de CPU synchrone dans la boucle d'événements (voir
    `_check_key`).
    """
    if key is None:
        key_bytes = b""
    elif isinstance(key, bytes):
        key_bytes = key
    else:
        key_bytes = key.encode("utf-8")

    if server_key is None:
        raise ValueError("server_key cannot be None")
    if isinstance(server_key, str):
        server_key = server_key.encode("utf-8")
    return hmac.digest(server_key, key_bytes, "sha256")


def build_router(
    supervisor,
    secret_key: bytes,
    server_key: bytes,
    server_key_iterations: int = 100000,
    admin_key: bytes | str | None = None,
    prefix: str = "",
    tags: list[str] | None = None,
    metrics_registry: MetricsRegistry | None = None,
    health_checker: HealthChecker | None = None,
    tenancy_enabled: bool = False,
    **kwargs,
) -> APIRouter:
    """
    Build the router by capturing the supervisor.

    admin_key : clé dédiée aux routes d'administration (enable/disable/
    reload/load/unload). Si absente, ces routes acceptent secret_key
    comme avant — la séparation est opt-in via app.admin_key.

    server_key_iterations : sans effet, conservé pour la compatibilité de la
    signature. La clé reçue n'est plus dérivée par PBKDF2 à chaque requête.
    """

    tags = tags or []

    # Empreintes des clés attendues, calculées une fois au démarrage.
    # `server_key_iterations` n'est plus utilisé : voir `_key_digest`.
    stored_hash = _key_digest(secret_key, server_key)
    stored_admin_hash = (
        _key_digest(admin_key, server_key) if admin_key is not None else None
    )

    def _check_key(api_key: str | None, expected_hash: bytes) -> None:
        if api_key is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="API key missing",
            )

        # Une empreinte rapide, pas un PBKDF2 : avant, chaque requête — clé
        # valide ou non — dérivait la clé reçue sur 100 000 itérations, soit
        # ~15 ms de CPU synchrone. Un processus plafonnait vers 60 requêtes par
        # seconde sur ces routes, toute la boucle d'événements (donc tous les
        # plugins) était gelée pendant chaque dérivation, et une clé fausse
        # coûtait autant qu'une bonne avant son 401.
        incoming_hash = _key_digest(api_key, server_key)

        # Comparaison à temps constant, sur deux empreintes de même longueur :
        # ni le contenu ni la longueur de la clé attendue ne fuient par le temps.
        if not hmac.compare_digest(incoming_hash, expected_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )

    async def verify_api_key(
        api_key: str | None = Security(_api_key_header),
    ) -> None:
        _check_key(api_key, stored_hash)

    async def verify_admin_key(
        api_key: str | None = Security(_api_key_header),
    ) -> None:
        # Sans admin_key configurée, les routes admin gardent l'exigence
        # historique (secret_key) — rétrocompatibilité.
        _check_key(api_key, stored_admin_hash or stored_hash)

    router = APIRouter(
        prefix=f"{prefix}/ipc",
        tags=tags,
        **kwargs,
    )

    # =========================
    # Routes
    # =========================
    #
    # NB : ces routes spécifiques (registry/enable/disable/reload/load) doivent être
    # déclarées AVANT le catch-all POST /{plugin_name}/{action} ci-dessous —
    # Starlette matche dans l'ordre de déclaration, et un POST sur
    # "/{plugin_name}/enable" correspondrait sinon toujours à call_plugin()
    # en premier (action="enable"), qui échoue faute de corps CallRequest.

    @router.get("/registry", dependencies=[Depends(verify_api_key)])
    async def plugins_registry() -> dict[str, Any]:
        """
        Table de vérité complète : tous les plugins présents sur disque, avec
        leur flag persisté (enabled) et leur état live — y compris les
        plugins désactivés ou jamais chargés. Le vrai « centre de contrôle ».
        """
        return {"plugins": supervisor.registry_table()}

    @router.post("/{plugin_name}/enable", dependencies=[Depends(verify_admin_key)])
    async def enable_plugin(plugin_name: str) -> dict[str, str]:
        await supervisor.enable(plugin_name)
        return {"status": "ok", "msg": f"Plugin '{plugin_name}' enabled"}

    @router.post("/{plugin_name}/disable", dependencies=[Depends(verify_admin_key)])
    async def disable_plugin(
        plugin_name: str, body: DisableRequest | None = None
    ) -> dict[str, str]:
        reason = body.reason if body else None
        await supervisor.disable(plugin_name, reason=reason)
        return {"status": "ok", "msg": f"Plugin '{plugin_name}' disabled"}

    @router.post("/{plugin_name}/reload", dependencies=[Depends(verify_admin_key)])
    async def reload_plugin(plugin_name: str) -> dict[str, str]:
        await supervisor.reload(plugin_name)
        return {"status": "ok", "msg": f"Plugin '{plugin_name}' reloaded"}

    @router.post("/{plugin_name}/load", dependencies=[Depends(verify_admin_key)])
    async def load_plugin(plugin_name: str) -> dict[str, str]:
        await supervisor.load(plugin_name)
        return {"status": "ok", "msg": f"Plugin '{plugin_name}' loaded"}

    @router.post(
        "/{plugin_name}/{action}",
        response_model=CallResponse,
        dependencies=[Depends(verify_api_key)],
    )
    async def call_plugin(
        plugin_name: str,
        action: str,
        body: CallRequest,
        request: Request,
    ) -> CallResponse:
        from ..tenancy.services import _validate_tenant
        from .auth import principal_tenant, resolve_principal_from_request

        if tenancy_enabled or getattr(request.state, "tenant_authenticated", False):
            if not getattr(request.state, "tenant_authenticated", False):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Authentification tenant requise.",
                )
            tenant_id = request.state.tenant_id
            principal = request.state.principal
        else:
            tenant_id = getattr(request.state, "tenant_id", "default")
            principal = await resolve_principal_from_request(request)
            bound_tenant = principal_tenant(principal)
            if bound_tenant is not None:
                try:
                    _validate_tenant(bound_tenant)
                except ValueError:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Tenant déclaré par le principal invalide.",
                    ) from None
                tenant_id = bound_tenant

        result = await supervisor.call(
            plugin_name,
            action,
            body.payload,
            tenant_id=tenant_id,
            principal=principal,
        )

        if not result:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Invalid supervisor response",
            )

        if result.get("status") == "error" and result.get("code") == "not_found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=result.get("msg", "Plugin not found"),
            )

        return CallResponse(
            status=result.get("status", "ok"),
            plugin=plugin_name,
            action=action,
            result=result,
        )

    @router.get("/status", dependencies=[Depends(verify_api_key)])
    async def plugins_status() -> dict[str, Any]:
        return supervisor.status()

    @router.get("/audit", dependencies=[Depends(verify_api_key)])
    async def ipc_audit(
        plugin: Optional[str] = None, limit: int = 100
    ) -> dict[str, Any]:
        """Journal des appels IPC (qui a appelé quoi, quand) + stats par plugin."""
        return {
            "calls": supervisor.ipc_audit(plugin, limit),
            "stats": supervisor.ipc_stats(),
        }

    @router.get("/events", dependencies=[Depends(verify_api_key)])
    async def events_activity(
        event: Optional[str] = None, limit: int = 100
    ) -> dict[str, Any]:
        """Activité récente de l'EventBus et du HookManager — plus de zone d'ombre sur les events."""
        return {
            "events": supervisor.events_activity(event, limit),
            "hooks": supervisor.hooks_activity(event, limit),
        }

    @router.delete("/{plugin_name}/unload", dependencies=[Depends(verify_admin_key)])
    async def unload_plugin(plugin_name: str) -> dict[str, str]:
        await supervisor.unload(plugin_name)
        return {"status": "ok", "msg": f"Plugin '{plugin_name}' unloaded"}

    @router.get("/health", dependencies=[Depends(verify_api_key)])
    async def health_check() -> dict:
        if health_checker is None:
            return {"status": "healthy", "checks": {}}
        return await health_checker.run_all()

    @router.get("/metrics", dependencies=[Depends(verify_api_key)])
    async def metrics_snapshot() -> dict:
        if metrics_registry is None:
            return {}
        return metrics_registry.snapshot()

    return router, verify_api_key
