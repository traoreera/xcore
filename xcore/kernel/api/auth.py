# xcore/kernel/api/auth.py
from __future__ import annotations

from contextvars import ContextVar
from typing import List, NotRequired, Protocol, TypedDict, runtime_checkable

from typing_extensions import Any


class AuthPayload(TypedDict):
    sub: str
    roles: NotRequired[List[str]]
    permissions: NotRequired[List[str]]
    user: NotRequired[dict[str, Any]]
    # Tenant organisationnel déclaré par le backend auth. Le header
    # X-Tenant-ID n'est qu'une sélection à vérifier contre ce claim.
    tenant: NotRequired[str]


class RequestAdapter(Protocol):
    headers: dict
    cookies: dict
    query_params: dict


@runtime_checkable
class AuthBackend(Protocol):
    async def decode_token(self, token: str) -> AuthPayload | None: ...

    async def extract_token(self, request: RequestAdapter) -> str | None: ...

    async def has_permission(self, payload: AuthPayload, permission: str) -> bool: ...


# ── Registry singleton ────────────────────────────────────────
_backend: AuthBackend | None = None


def register_auth_backend(backend: AuthBackend) -> None:
    """
    Appelé par le plugin auth dans on_load().
    Enregistre l'implémentation active.
    """
    global _backend
    if not isinstance(backend, AuthBackend):
        raise TypeError(
            f"{type(backend).__name__} ne respecte pas le protocole AuthBackend. "
            "Implémentez decode_token() et extract_token()."
        )
    _backend = backend


def unregister_auth_backend() -> None:
    """Appelé par le plugin auth dans on_unload()."""
    global _backend
    _backend = None


def get_auth_backend() -> AuthBackend | None:
    return _backend


def has_auth_backend() -> bool:
    return _backend is not None


# Contexte principal de la requête HTTP ou de l'appel IPC. Le middleware HTTP
# le pose à la frontière requête; PluginSupervisor._dispatch() le remplace
# temporairement pour chaque appel imbriqué.
_current_principal: ContextVar["AuthPayload | None"] = ContextVar(
    "xcore_current_principal", default=None
)


def get_current_principal() -> AuthPayload | None:
    """
    Principal (sub/roles/permissions) résolu pour l'appel IPC en cours via
    l'AuthBackend enregistré — None si aucun token n'a été transmis ou résolu.
    """
    return _current_principal.get()


def principal_tenant(
    payload: AuthPayload | None, claim: str | None = None
) -> str | None:
    """
    Tenant déclaré par le principal authentifié, s'il existe : claim
    `tenant` dédié, à défaut `user.tenant`. None si absent; le code qui exige
    une portée tenant doit alors refuser la requête.

    `claim` (`tenancy.tenant_claim`) nomme un AUTRE claim, lu à la racine puis
    sous `user` — rien d'autre n'est tenté. Un fournisseur d'identité qui écrit
    `tenant_id` était sinon refusé à chaque requête en `tenant_claim_required`,
    sans qu'aucun réglage ne permette de le lui dire. Par défaut (None), le
    comportement est inchangé.
    """
    if not isinstance(payload, dict) or not payload:
        return None
    names = (claim,) if claim else ("tenant",)
    for name in names:
        tenant = payload.get(name)
        if not tenant:
            user = payload.get("user")
            if isinstance(user, dict):
                tenant = user.get(name)
        if tenant:
            return tenant
    return None


async def resolve_principal_from_request(request: RequestAdapter) -> AuthPayload | None:
    """
    Résolution best-effort de l'utilisateur depuis une requête HTTP entrante,
    via l'AuthBackend enregistré. Retourne None si aucun backend n'est enregistré,
    si aucun token n'est présent ou si le token est invalide. Les appels du
    backend peuvent lever; les frontières qui exigent un principal doivent
    traiter l'absence ou l'échec comme un refus.
    """
    backend = get_auth_backend()
    if backend is None:
        return None
    token = await backend.extract_token(request)
    if token is None:
        return None
    return await backend.decode_token(token)
