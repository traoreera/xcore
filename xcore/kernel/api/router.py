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
    (voir `_ExpectedKey`) ; conservée pour le code qui l'importe.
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


# Largeur fixe (octets) sur laquelle les clés d'API sont comparées : au-delà de
# toute clé raisonnable (128 octets aléatoires en base64 font 172 caractères).
# Une clé attendue plus longue élargit la comparaison à sa propre taille, donc
# la justesse ne dépend jamais de cette constante.
_KEY_COMPARE_WIDTH = 256


def _key_bytes(key: Optional[str | bytes]) -> bytes:
    if key is None:
        return b""
    if isinstance(key, bytes):
        return key
    return key.encode("utf-8")


class _ExpectedKey:
    """
    Une clé d'API attendue, prête à être comparée à celle d'une requête.

    La comparaison est directe, à temps constant et sur une largeur fixe :
      - à temps constant (`hmac.compare_digest`) : le temps ne dépend pas du
        nombre d'octets corrects ;
      - sur une largeur fixe : la clé reçue est tronquée puis complétée à la
        même taille que la clé attendue, donc ce sont toujours autant d'octets
        qui sont comparés — le temps ne dépend pas non plus de la longueur de
        la clé attendue. La longueur réelle est vérifiée à part.

    Aucun hachage : la clé attendue est en clair dans la configuration du
    serveur, il n'y a pas d'empreinte à protéger. La dériver par PBKDF2 à
    chaque requête, comme avant, ne protégeait rien et coûtait ~15 ms de CPU
    synchrone dans la boucle d'événements (voir `_check_key`).
    """

    __slots__ = ("_padded", "_length", "_width")

    def __init__(self, key: Optional[str | bytes]) -> None:
        raw = _key_bytes(key)
        self._length = len(raw)
        self._width = max(_KEY_COMPARE_WIDTH, len(raw))
        self._padded = raw.ljust(self._width, b"\0")

    def matches(self, candidate: Optional[str | bytes]) -> bool:
        """True si, et seulement si, `candidate` est exactement la clé attendue."""
        raw = _key_bytes(candidate)
        width = self._width
        # Pas de sortie anticipée, même pour une clé trop longue : c'est
        # toujours `width` octets contre `width` octets.
        same = hmac.compare_digest(raw[:width].ljust(width, b"\0"), self._padded)
        # La troncature et le complément (octets nuls) font coïncider des clés
        # différentes — la clé suivie d'octets nuls, par exemple : la longueur
        # réelle tranche.
        return same and len(raw) == self._length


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

    server_key, server_key_iterations : n'interviennent plus dans la
    vérification de la clé d'API (ils servaient de sel et de nombre
    d'itérations à la dérivation PBKDF2 faite à chaque requête). Conservés pour
    la compatibilité de la signature ; `server_key` reste obligatoire.
    """

    tags = tags or []

    if server_key is None:
        raise ValueError("server_key cannot be None")

    # Clés attendues, préparées une fois au démarrage.
    expected_key = _ExpectedKey(secret_key)
    expected_admin_key = _ExpectedKey(admin_key) if admin_key is not None else None

    def _check_key(api_key: str | None, expected: _ExpectedKey) -> None:
        if api_key is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="API key missing",
            )

        # Avant, chaque requête — clé valide ou non — dérivait la clé reçue par
        # PBKDF2 sur 100 000 itérations, soit ~15 ms de CPU synchrone. Un
        # processus plafonnait vers 60 requêtes par seconde sur ces routes,
        # toute la boucle d'événements (donc tous les plugins) était gelée
        # pendant chaque dérivation, et une clé fausse coûtait autant qu'une
        # bonne avant son 401.
        if not expected.matches(api_key):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )

    async def verify_api_key(
        api_key: str | None = Security(_api_key_header),
    ) -> None:
        _check_key(api_key, expected_key)

    async def verify_admin_key(
        api_key: str | None = Security(_api_key_header),
    ) -> None:
        # Sans admin_key configurée, les routes admin gardent l'exigence
        # historique (secret_key) — rétrocompatibilité.
        _check_key(api_key, expected_admin_key or expected_key)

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
