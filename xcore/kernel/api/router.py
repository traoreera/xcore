"""
——— Router FastAPI unique pour tous les plugins.
Construit dynamiquement à partir du PluginSupervisor.
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from ..observability import MetricsRegistry, HealthChecker

from fastapi import APIRouter, Depends, HTTPException, Request, Security, status
from fastapi.datastructures import DefaultPlaceholder
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, TypeAdapter
from starlette.responses import Response
from starlette.routing import Match

try:  # FastAPI récent : télémétrie OpenTelemetry intégrée au gestionnaire de route
    from fastapi.telemetry import get_telemetry_data as _fastapi_telemetry
except ImportError:  # pragma: no cover - FastAPI sans ce module
    _fastapi_telemetry = None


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


# Actions réservées : les routes d'administration POST /{plugin_name}/<nom>.
# La route d'appel POST /{plugin_name}/{action} ne les prend pas pour elle
# (`_CallRoute.matches`), ce qui permet de l'essayer EN TÊTE du routeur :
# FastAPI essaie les routes d'un routeur inclus dans l'ordre, deux fois par
# requête, et la route d'appel — de loin la plus fréquentée — était la sixième.
RESERVED_ACTIONS = ("enable", "disable", "reload", "load")


# Sérialise une `CallResponse` comme FastAPI le fait pour une route à
# `response_model` : par pydantic, directement en octets JSON.
_dump_call_response = TypeAdapter(CallResponse).dump_json


def _is_plain_json(content_type: str | None) -> bool:
    """
    Vrai pour `application/json`, avec ou sans paramètres (`; charset=utf-8`).

    FastAPI accepte d'autres écritures (`application/x+json`…) : elles ne sont
    pas reconnues ici, et c'est la route d'origine qui les traite.
    """
    if content_type is None:
        return False
    if content_type == "application/json":
        return True
    return content_type.partition(";")[0].strip().lower() == "application/json"


def _as_call_request(data: Any) -> "CallRequest | None":
    """Le corps décodé d'une requête d'appel, ou None s'il n'est pas valide."""
    try:
        return CallRequest.model_validate(data)
    except Exception:
        return None


async def _json_of(request: Request) -> Any:
    """
    Le corps JSON de la requête, ou `_NOT_JSON`.

    Par `request.json()` et non une analyse à part : c'est l'objet que la
    requête garde et que la route d'origine valide. Un backend
    d'authentification qui le modifie (retirer un secret du corps avant qu'il
    n'atteigne le plugin) doit modifier ce que le plugin reçoit.
    """
    try:
        return await request.json()
    except Exception:
        return _NOT_JSON


_NOT_JSON: Any = object()


def _with_failed_body(request: Request, error: Exception) -> Request:
    """
    La même requête, dont la lecture du corps lève `error`.

    Quand le flux du corps échoue (limite de taille posée par un middleware,
    client parti…), la route d'origine doit recevoir CETTE erreur : c'est elle
    qui décide de la réponse. Lui rendre la requête telle quelle lui ferait
    relire un flux déjà entamé.
    """

    async def receive():
        raise error

    return Request(request.scope, receive)


def _dependency_calls(dependant) -> list[Any]:
    """Les fonctions de dépendance d'un `Dependant`, sous-dépendances comprises."""
    calls: list[Any] = []
    for sub in dependant.dependencies:
        calls.append(sub.call)
        calls.extend(_dependency_calls(sub))
    return calls


def _fast_call_provider(legacy, endpoint, expected_dependencies: list[Any]):
    """
    Dit si le chemin rapide peut remplacer `legacy`, le gestionnaire que FastAPI
    a construit pour la route d'appel. Retourne `(True, fournisseur des
    dependency_overrides)` ou `(False, None)`.

    La question est posée au gestionnaire LUI-MÊME, en lisant ce qu'il a
    capturé : lui seul connaît ce qui s'applique réellement à la route une fois
    le routeur inclus dans une application. Trois choses doivent être vraies :

      - il sert bien `endpoint`, la fonction de la route d'appel ;
      - ses dépendances sont exactement celles que xcore déclare — une
        application peut en ajouter (`include_router(dependencies=…)`,
        `FastAPI(dependencies=…)`) et le chemin rapide les sauterait ;
      - la réponse part dans la classe JSON par défaut, pas dans une classe
        choisie par l'application (`default_response_class`).

    Sinon, ou si un FastAPI futur ne se laisse plus lire ainsi, la réponse est
    `False` : la route d'origine sert chaque requête, comme avant. Le doute
    coûte de la vitesse, jamais une vérification.
    """
    try:
        seen = inspect.getclosurevars(legacy).nonlocals
        dependant = seen["dependant"]
        response_class = seen["response_class"]
        if (
            dependant.call is endpoint
            and _dependency_calls(dependant) == expected_dependencies
            and isinstance(response_class, DefaultPlaceholder)
            and response_class.value is JSONResponse
        ):
            return True, seen["dependency_overrides_provider"]
    except Exception:
        pass
    return False, None


def _call_route_class(
    *,
    supervisor,
    expected_key: "_ExpectedKey",
    endpoint,
    expected_dependencies: list[Any],
    tenant_and_principal,
    call_response,
) -> type[APIRoute]:
    """
    La classe de route de POST /{plugin_name}/{action} avec son chemin rapide.

    Elle reçoit de `build_router` ce que la route d'origine utilise elle-même —
    la clé attendue, l'endpoint, ses dépendances, la résolution du tenant et la
    mise en forme du résultat : les deux chemins partagent ces fonctions.
    """

    class _CallRoute(APIRoute):
        """
        Chemin rapide de la route d'appel.

        Pour cette route, la machinerie générique de FastAPI — résolution des
        dépendances, validation du corps par champ, analyse du `Content-Type`
        par `email.message`, revalidation de la réponse — coûtait 60 % d'une
        requête, pour une forme connue d'avance : une clé dans un en-tête, un
        corps JSON `{"payload": {…}}`, une `CallResponse` en sortie.

        Le gestionnaire ci-dessous traite directement le cas nominal avec les
        MÊMES fonctions (clé, modèle du corps, tenant et principal, mise en
        forme, sérialiseur pydantic). Dès qu'une requête sort de ce cas — clé
        absente, vide ou fausse, `Content-Type` inhabituel, corps illisible ou
        invalide — elle est rendue au gestionnaire d'origine, qui produit
        l'erreur : aucun message d'erreur n'est réécrit ici. Idem si
        l'application a posé des `dependency_overrides`, si la télémétrie de
        FastAPI suit la requête, si le routeur est servi hors d'une application
        FastAPI, ou si la route n'est plus exactement celle déclarée (voir
        `_fast_call_provider`).
        """

        def matches(self, scope):
            match, child_scope = super().matches(scope)
            if match is not Match.NONE:
                # Cette route est essayée AVANT les routes d'administration :
                # leurs chemins ne sont pas pour elle. Avec ou sans saut de
                # ligne final, comme le `$` de leur motif.
                action = child_scope["path_params"].get("action")
                if (
                    isinstance(action, str)
                    and action.removesuffix("\n") in RESERVED_ACTIONS
                ):
                    return Match.NONE, {}
            return match, child_scope

        def get_route_handler(self):
            legacy = super().get_route_handler()
            usable, provider = _fast_call_provider(
                legacy, endpoint, expected_dependencies
            )
            if not usable:
                return legacy

            async def fast(request: Request) -> Response:
                if (
                    (
                        provider is not None
                        and getattr(provider, "dependency_overrides", None)
                    )
                    or (
                        _fastapi_telemetry is not None
                        and _fastapi_telemetry() is not None
                    )
                    # Hors d'une application FastAPI, la route d'origine refuse
                    # de servir : ce n'est pas au chemin rapide d'en décider.
                    or not isinstance(
                        request.scope.get("fastapi_middleware_astack"), AsyncExitStack
                    )
                ):
                    return await legacy(request)

                headers = request.headers
                api_key = headers.get(_KEY_HEADER_NAME)
                # `not api_key` et non `is None` : FastAPI tient un en-tête VIDE
                # pour une clé absente, et une clé configurée vide lui serait
                # sinon « égale ».
                if (
                    not api_key
                    or not expected_key.matches(api_key)
                    or not _is_plain_json(headers.get("content-type"))
                ):
                    return await legacy(request)

                failure: Exception | None = None
                try:
                    await request.body()
                except Exception as exc:
                    failure = exc
                if failure is not None:
                    return await legacy(_with_failed_body(request, failure))
                data = await _json_of(request)
                body = None if data is _NOT_JSON else _as_call_request(data)
                if body is None:
                    # JSON illisible ou corps invalide : la route d'origine
                    # relit le corps (gardé par la requête) et produit l'erreur.
                    return await legacy(request)

                params = request.path_params
                plugin_name, action = params["plugin_name"], params["action"]
                tenant_id, principal = await tenant_and_principal(request)
                result = await supervisor.call(
                    plugin_name,
                    action,
                    body.payload,
                    tenant_id=tenant_id,
                    principal=principal,
                )
                return Response(
                    content=_dump_call_response(
                        call_response(plugin_name, action, result), by_alias=True
                    ),
                    media_type="application/json",
                )

            return fast

    return _CallRoute


# =========================
# Security
# =========================

_KEY_HEADER_NAME = "X-Plugin-Key"

_api_key_header = APIKeyHeader(
    name=_KEY_HEADER_NAME,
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
    fast_call_route: bool = True,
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

    fast_call_route : `False` force la route FastAPI d'origine pour
    POST /{plugin}/{action} (voir `_CallRoute` plus bas). Interrupteur de repli,
    sans effet sur le comportement.
    """
    from ..tenancy.services import _validate_tenant
    from .auth import principal_tenant, resolve_principal_from_request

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
    # ── Appel d'une action : POST /{plugin_name}/{action} ───────────────────
    #
    # Ces deux aides portent toute la logique de la route. Elles sont appelées
    # par la route FastAPI ET par son chemin rapide : toute règle qui change
    # doit changer ici, jamais dans un seul des deux.

    async def _tenant_and_principal(request: Request) -> tuple[Any, Any]:
        """Tenant et principal au nom desquels l'action est appelée."""
        state = request.state
        authenticated = getattr(state, "tenant_authenticated", False)
        if tenancy_enabled or authenticated:
            if not authenticated:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Authentification tenant requise.",
                )
            return state.tenant_id, state.principal

        tenant_id = getattr(state, "tenant_id", "default")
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
        return tenant_id, principal

    def _call_response(plugin_name: str, action: str, result: Any) -> CallResponse:
        """Le résultat du supervisor, vérifié et mis en forme."""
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

    async def call_plugin(
        plugin_name: str,
        action: str,
        body: CallRequest,
        request: Request,
    ) -> CallResponse:
        tenant_id, principal = await _tenant_and_principal(request)
        result = await supervisor.call(
            plugin_name,
            action,
            body.payload,
            tenant_id=tenant_id,
            principal=principal,
        )
        return _call_response(plugin_name, action, result)

    _CallRoute = _call_route_class(
        supervisor=supervisor,
        expected_key=expected_key,
        endpoint=call_plugin,
        expected_dependencies=[verify_api_key, _api_key_header],
        tenant_and_principal=_tenant_and_principal,
        call_response=_call_response,
    )

    call_route: dict[str, Any] = {
        "methods": ["POST"],
        "response_model": CallResponse,
        "dependencies": [Depends(verify_api_key)],
    }

    # Le chemin rapide ne vaut que pour le routeur tel que xcore le construit.
    # Avec une classe de route fournie par l'appelant (`route_class=`), ou
    # l'interrupteur coupé, la route d'appel est déclarée plus bas, à sa place et
    # sous sa forme historiques : le routeur est alors exactement celui d'avant.
    fast_route = fast_call_route and router.route_class is APIRoute
    if fast_route:
        # Déclarée la PREMIÈRE : FastAPI essaie les routes d'un routeur inclus
        # dans l'ordre, deux fois par requête, et celle-ci — de loin la plus
        # fréquentée — était la sixième. `_CallRoute.matches` lui fait laisser
        # aux routes d'administration les chemins de `RESERVED_ACTIONS` : toute
        # nouvelle route POST "/{plugin_name}/<nom>" doit y ajouter son nom
        # (gardé par test_http_call_route.py).
        router.add_api_route(
            "/{plugin_name}/{action}",
            call_plugin,
            route_class_override=_CallRoute,
            **call_route,
        )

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

    # NB : sans le chemin rapide, la route d'appel reste ici, APRÈS les routes
    # spécifiques ci-dessus — Starlette choisit dans l'ordre de déclaration, et
    # un POST sur "/{plugin_name}/enable" lui reviendrait sinon (action="enable").
    if not fast_route:
        router.add_api_route("/{plugin_name}/{action}", call_plugin, **call_route)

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
