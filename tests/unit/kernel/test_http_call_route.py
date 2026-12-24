"""Chemin rapide de la route d'appel POST {prefix}/ipc/{plugin}/{action}.

La route garde sa déclaration FastAPI (schéma OpenAPI, dépendances, modèle de
réponse) mais son cas nominal est servi sans la machinerie générique de FastAPI,
qui coûtait 60 % d'une requête. Tout ce qui sort du cas nominal est rendu à la
route d'origine.

Le contrat testé ici : pour TOUTE requête, la réponse est celle que la route
d'origine aurait donnée — même statut, mêmes en-têtes, mêmes octets, même
exception le cas échéant. Chaque scénario est donc joué sur deux applications,
l'une avec le chemin rapide, l'autre sans (`fast_call_route=False`), et les deux
réponses sont comparées.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import json
import random
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from xcore.kernel.api import auth
from xcore.kernel.api import router as router_mod
from xcore.kernel.api.router import (
    RESERVED_ACTIONS,
    _fast_call_provider,
    _is_plain_json,
    build_router,
)

KEY = "clé-d-api-de-test"
ADMIN_KEY = "clé-admin-de-test"
JSON = "application/json"
OK_HEADERS = {"X-Plugin-Key": KEY, "Content-Type": JSON}
CALL = "/app/ipc/shop/list"


# ── Doublures ───────────────────────────────────────────────────────────────


class _Supervisor:
    """Rend le résultat qu'on lui a confié et note comment il a été appelé."""

    def __init__(self) -> None:
        self.result: Any = {"status": "ok", "items": [1, 2]}
        self.error: Exception | None = None
        self.calls: list[tuple] = []
        self.admin = MagicMock()
        for name in ("enable", "disable", "reload", "load", "unload"):
            setattr(self, name, AsyncMock())

    async def call(self, plugin, action, payload, *, tenant_id, principal):
        self.calls.append((plugin, action, payload, tenant_id, principal))
        if self.error is not None:
            raise self.error
        return self.result

    def status(self) -> dict:
        return {"plugins": []}

    def registry_table(self) -> list:
        return []


class _StampingRoute(APIRoute):
    """Une classe de route d'application : elle marque chaque réponse."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request):
            response = await original(request)
            response.headers["X-Stamped"] = "oui"
            return response

        return handler


@dataclasses.dataclass
class _Reply:
    status: int
    headers: list[tuple[bytes, bytes]]
    body: bytes
    error: str | None

    def json(self) -> Any:
        return json.loads(self.body)


async def _send(
    app,
    path: str = CALL,
    *,
    method: str = "POST",
    body: bytes | list[bytes] = b'{"payload": {}}',
    headers: dict[str, str] | None = None,
    state: dict | None = None,
    receive=None,
) -> _Reply:
    """Une requête ASGI brute : aucun client HTTP entre le test et l'application."""
    if headers is None:
        headers = OK_HEADERS
    chunks = [body] if isinstance(body, bytes) else list(body)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in headers.items()
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
        "state": dict(state or {}),
    }
    sent: list[dict] = []

    async def read_chunks() -> dict:
        if chunks:
            chunk = chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    error = None
    try:
        await app(scope, receive or read_chunks, send)
    except Exception as exc:  # ServerErrorMiddleware répond 500 puis relance
        error = type(exc).__name__
    start = next(m for m in sent if m["type"] == "http.response.start")
    return _Reply(
        status=start["status"],
        headers=sorted(start["headers"]),
        body=b"".join(m.get("body", b"") for m in sent if "body" in m),
        error=error,
    )


def _app(
    supervisor,
    *,
    fast: bool = True,
    tenancy: bool = False,
    secret_key: bytes | None = KEY.encode(),
    router_kwargs: dict | None = None,
    **kwargs,
) -> FastAPI:
    router, verify = build_router(
        supervisor=supervisor,
        secret_key=secret_key,
        server_key=b"server",
        admin_key=ADMIN_KEY,
        prefix="/app",
        tenancy_enabled=tenancy,
        fast_call_route=fast,
        **(router_kwargs or {}),
    )
    app = FastAPI(**kwargs.pop("app_kwargs", {}))
    app.include_router(router, **kwargs)
    app.state.verify_api_key = verify
    return app


@pytest.fixture
def supervisor() -> _Supervisor:
    return _Supervisor()


@pytest.fixture
def fast_hits(monkeypatch) -> list:
    """
    Une entrée par requête que le chemin rapide a prise en charge : il est le
    seul à valider le corps par `CallRequest.model_validate`.
    """
    hits: list = []
    original = router_mod.CallRequest.model_validate

    def spy(data, *args, **kwargs):
        model = original(data, *args, **kwargs)
        hits.append(data)
        return model

    monkeypatch.setattr(router_mod.CallRequest, "model_validate", spy)
    return hits


async def _both(
    supervisor, fast_hits, *, tenancy: bool = False, app: dict | None = None, **request
) -> _Reply:
    """
    Joue la requête sur la route d'origine puis sur le chemin rapide, exige la
    même réponse et le même appel au supervisor, et rend la réponse.
    """
    legacy_app = _app(supervisor, fast=False, tenancy=tenancy, **(app or {}))
    fast_app = _app(supervisor, fast=True, tenancy=tenancy, **(app or {}))

    before = len(supervisor.calls)
    expected = await _send(legacy_app, **request)
    legacy_calls = supervisor.calls[before:]
    assert fast_hits == [], "la route d'origine ne passe jamais par le chemin rapide"

    before = len(supervisor.calls)
    got = await _send(fast_app, **request)
    assert got == expected
    assert supervisor.calls[before:] == legacy_calls
    return got


# ── Cas nominal ─────────────────────────────────────────────────────────────


async def test_the_fast_path_serves_the_nominal_request(supervisor, fast_hits):
    reply = await _both(supervisor, fast_hits, body=b'{"payload": {"page": 2}}')

    assert reply.status == 200
    assert reply.json() == {
        "status": "ok",
        "plugin": "shop",
        "action": "list",
        "result": {"status": "ok", "items": [1, 2]},
    }
    assert (b"content-type", b"application/json") in reply.headers
    assert supervisor.calls[-1] == ("shop", "list", {"page": 2}, "default", None)
    assert len(fast_hits) == 1, "servi par le chemin rapide"


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b'{"payload": {}}',
        b'{"payload": {"a": [1, 2.5, null, true, {"b": "c"}]}, "ignored": 1}',
        '{"payload": {"nom": "été ☀", "clé": "값"}}'.encode(),
        b'  {"payload": {"spaces": true}}  ',
        json.dumps({"payload": {"blob": "x" * 200_000}}).encode(),
        '{"payload": {"utf16": true}}'.encode("utf-16"),
    ],
)
async def test_valid_bodies(supervisor, fast_hits, body):
    reply = await _both(supervisor, fast_hits, body=body)

    assert reply.status == 200
    assert len(fast_hits) == 1


async def test_a_body_arriving_in_several_chunks(supervisor, fast_hits):
    reply = await _both(
        supervisor, fast_hits, body=[b'{"payl', b'oad": {"n"', b": 1}}"]
    )

    assert reply.status == 200
    assert supervisor.calls[-1][2] == {"n": 1}
    assert len(fast_hits) == 1


@pytest.mark.parametrize(
    "content_type",
    [JSON, "application/json; charset=utf-8", "Application/JSON", "application/json;"],
)
async def test_plain_json_content_types_take_the_fast_path(
    supervisor, fast_hits, content_type
):
    reply = await _both(
        supervisor,
        fast_hits,
        headers={"X-Plugin-Key": KEY, "Content-Type": content_type},
    )

    assert reply.status == 200
    assert len(fast_hits) == 1


async def test_header_names_are_case_insensitive(supervisor, fast_hits):
    reply = await _both(
        supervisor, fast_hits, headers={"x-PLUGIN-key": KEY, "CONTENT-TYPE": JSON}
    )

    assert reply.status == 200
    assert len(fast_hits) == 1


class _Color(enum.Enum):
    RED = "red"


class _Item(BaseModel):
    sku: str
    price: decimal.Decimal


@dataclasses.dataclass
class _Point:
    x: int
    y: int


EXOTIC_RESULTS = [
    {"status": "ok", "when": datetime.datetime(2026, 12, 24, 8, 30, 1, 250)},
    {"status": "ok", "day": datetime.date(2026, 12, 24), "t": datetime.time(8, 30)},
    {"status": "ok", "took": datetime.timedelta(seconds=90, milliseconds=5)},
    {"status": "ok", "amount": decimal.Decimal("12.50")},
    {"status": "ok", "id": uuid.UUID("12345678-1234-5678-1234-567812345678")},
    {"status": "ok", "raw": b"octets", "tags": {"seul"}, "pair": (1, 2)},
    {"status": "ok", "color": _Color.RED, "item": _Item(sku="a", price="1.10")},
    {"status": "ok", "point": _Point(1, 2), "nested": [{"deep": (1, [2, {"k": 3}])}]},
    {"status": "ok", "floats": [1e16, 1.5e-7, 0.1 + 0.2, -0.0, 3.0]},
    {"status": "ok", "nan": float("nan"), "inf": float("inf")},
    {"status": "ok", "keys": {7: "sept", 2.5: "deux", True: "vrai", None: "nul"}},
    {"status": "ok", "big": 2**80, "text": 'quote " slash \\ ctrl \x01 é'},
    {"status": "error", "code": "quota", "msg": "trop d'appels"},
    {"status": "ok"},
    {"other": 1},
]


@pytest.mark.parametrize("result", EXOTIC_RESULTS, ids=lambda r: ",".join(map(str, r)))
async def test_any_result_is_serialised_like_the_original_route(
    supervisor, fast_hits, result
):
    """
    Un plugin trusted rend des objets Python quelconques : dates, décimaux,
    ensembles, modèles… Le chemin rapide passe par le même sérialiseur pydantic
    que FastAPI : mêmes octets, pas seulement le même JSON.
    """
    supervisor.result = result

    reply = await _both(supervisor, fast_hits)

    assert reply.status == 200
    assert len(fast_hits) == 1


# ── Résultats que la route refuse ───────────────────────────────────────────


@pytest.mark.parametrize("result", [None, {}, [], "", 0])
async def test_an_empty_result_is_a_500(supervisor, fast_hits, result):
    supervisor.result = result

    reply = await _both(supervisor, fast_hits)

    assert reply.status == 500
    assert reply.json() == {"detail": "Invalid supervisor response"}
    assert len(fast_hits) == 1, "même refus, produit par le chemin rapide"


async def test_an_unknown_plugin_is_a_404(supervisor, fast_hits):
    supervisor.result = {"status": "error", "code": "not_found", "msg": "pas de shop"}

    reply = await _both(supervisor, fast_hits)

    assert reply.status == 404
    assert reply.json() == {"detail": "pas de shop"}


@pytest.mark.parametrize(
    "result",
    [
        {"status": 200},  # `status` doit être une chaîne
        {"status": "ok", 7: "clé non textuelle"},
        ["pas", "un", "dict"],
        {"status": "ok", "handle": object()},  # non sérialisable
    ],
)
async def test_a_result_the_response_model_rejects_fails_the_same_way(
    supervisor, fast_hits, result
):
    supervisor.result = result

    reply = await _both(supervisor, fast_hits)

    assert reply.status == 500
    assert reply.error is not None, "même exception que la route d'origine"


async def test_an_exception_from_the_plugin_propagates(supervisor, fast_hits):
    supervisor.error = RuntimeError("plugin en panne")

    reply = await _both(supervisor, fast_hits)

    assert (reply.status, reply.error) == (500, "RuntimeError")


async def test_an_http_exception_from_the_supervisor_is_answered(supervisor, fast_hits):
    supervisor.error = HTTPException(status_code=429, detail="doucement")

    reply = await _both(supervisor, fast_hits)

    assert reply.status == 429
    assert reply.json() == {"detail": "doucement"}


# ── Hors du cas nominal : la route d'origine répond ─────────────────────────


@pytest.mark.parametrize(
    "headers, status",
    [
        ({"Content-Type": JSON}, 401),  # pas de clé
        ({"X-Plugin-Key": "fausse", "Content-Type": JSON}, 401),
        ({"X-Plugin-Key": "", "Content-Type": JSON}, 401),
        ({"X-Plugin-Key": KEY + "x", "Content-Type": JSON}, 401),
        ({"X-Plugin-Key": KEY}, 422),  # pas de Content-Type : corps non JSON
        ({"X-Plugin-Key": KEY, "Content-Type": "text/plain"}, 422),
        (
            {"X-Plugin-Key": KEY, "Content-Type": "application/x-www-form-urlencoded"},
            422,
        ),
        ({"X-Plugin-Key": KEY, "Content-Type": "application/vnd.api+json"}, 200),
        ({"X-Plugin-Key": KEY, "Content-Type": "application/jsonx"}, 422),
        ({"X-Plugin-Key": KEY, "Content-Type": "json"}, 422),
    ],
)
async def test_unusual_headers_are_left_to_the_original_route(
    supervisor, fast_hits, headers, status
):
    reply = await _both(supervisor, fast_hits, headers=headers)

    assert reply.status == status
    assert fast_hits == [], "rendu à la route d'origine avant toute validation"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{",
        b"pas du json",
        b"\xff\xfe\xfd",
        b"[]",
        b'"texte"',
        b"null",
        b"42",
        b'{"payload": null}',
        b'{"payload": []}',
        b'{"payload": "texte"}',
        b'{"payload": 3}',
    ],
)
async def test_invalid_bodies_get_the_original_error(supervisor, fast_hits, body):
    reply = await _both(supervisor, fast_hits, body=body)

    assert reply.status in (400, 422)
    assert supervisor.calls == [], "le plugin n'est jamais appelé"
    assert fast_hits == []


async def test_a_bad_key_with_a_bad_body_keeps_the_original_precedence(
    supervisor, fast_hits
):
    """La route d'origine lit le corps avant de vérifier la clé : 422, pas 401."""
    reply = await _both(
        supervisor,
        fast_hits,
        body=b"{",
        headers={"X-Plugin-Key": "fausse", "Content-Type": JSON},
    )

    assert reply.status == 422


@pytest.mark.parametrize("configured", [b"", None])
@pytest.mark.parametrize("sent", ["", None, "quelque chose"])
async def test_an_empty_configured_key_never_opens_the_route(
    supervisor, fast_hits, configured, sent
):
    """
    Clé d'API configurée vide (`secret_key: "${VAR}"` avec VAR non définie) :
    FastAPI tient un en-tête vide pour une clé absente et répond 401. Comparé
    à la clé attendue, cet en-tête vide lui serait « égal » — le chemin rapide
    servait alors la requête sans clé.
    """
    headers = {"Content-Type": JSON}
    if sent is not None:
        headers["X-Plugin-Key"] = sent

    reply = await _both(
        supervisor, fast_hits, headers=headers, app={"secret_key": configured}
    )

    assert reply.status == 401
    assert supervisor.calls == [] and fast_hits == []


def _failing_receive(error: Exception, *, after: list[bytes] = (), once: bool = False):
    """Un flux de corps qui lève `error` (après `after`), puis livre un corps valide."""
    chunks = list(after)
    state = {"raised": False}

    async def receive() -> dict:
        if chunks:
            return {"type": "http.request", "body": chunks.pop(0), "more_body": True}
        if not state["raised"] or not once:
            state["raised"] = True
            raise error
        return {"type": "http.request", "body": b'{"payload": {}}', "more_body": False}

    return receive


@pytest.mark.parametrize(
    "make_error, status",
    [
        (lambda: HTTPException(status_code=413, detail="corps trop gros"), 413),
        (lambda: HTTPException(status_code=503, detail="indisponible"), 503),
        (lambda: RuntimeError("flux cassé"), 400),
        (lambda: OSError("connexion perdue"), 400),
    ],
)
@pytest.mark.parametrize("after", [[], [b'{"payl']])
@pytest.mark.parametrize("once", [False, True])
async def test_a_failing_body_stream_gets_the_original_answer(
    supervisor, fast_hits, make_error, status, after, once
):
    """
    Un middleware qui borne la taille du corps lève depuis `receive`. Le chemin
    rapide avalait l'erreur puis rendait à la route d'origine un flux déjà
    entamé : 400 au lieu de 413, attente sans fin derrière un vrai serveur — ou
    200 et un appel au plugin si le flux « marchait » à la seconde lecture.
    """
    legacy_app = _app(supervisor, fast=False)
    fast_app = _app(supervisor, fast=True)

    expected = await _send(
        legacy_app, receive=_failing_receive(make_error(), after=after, once=once)
    )
    got = await _send(
        fast_app, receive=_failing_receive(make_error(), after=after, once=once)
    )

    assert got == expected
    assert got.status == status
    assert supervisor.calls == [], "le plugin n'est jamais appelé"


async def test_the_original_error_keeps_no_trace_of_the_fast_path(supervisor):
    """
    L'erreur de validation produite par la route d'origine ne doit pas porter,
    en `__context__`, l'exception que le chemin rapide a rencontrée avant de lui
    rendre la requête (un gestionnaire d'erreurs ou un journal la verrait).
    """
    from fastapi.exceptions import RequestValidationError

    contexts = {}
    for fast in (False, True):
        app = _app(supervisor, fast=fast)

        @app.exception_handler(RequestValidationError)
        async def record(request, exc, fast=fast):
            contexts[fast] = exc.__context__
            return JSONResponse({"detail": "invalide"}, status_code=422)

        reply = await _send(app, body=b'{"payload": 3}')
        assert reply.status == 422

    assert contexts == {False: None, True: None}


@pytest.mark.parametrize(
    "value, plain",
    [
        ("application/json", True),
        ("application/json; charset=utf-8", True),
        ("application/json ; charset=utf-8", True),
        ("APPLICATION/JSON", True),
        ("application/json;", True),
        (None, False),
        ("", False),
        ("application/jsonl", False),
        ("application/x+json", False),
        ("text/json", False),
        ("application/json, text/plain", False),
    ],
)
def test_what_counts_as_plain_json(value, plain):
    assert _is_plain_json(value) is plain


# ── Tenant et principal ─────────────────────────────────────────────────────


async def test_tenancy_requires_an_authenticated_tenant(supervisor, fast_hits):
    reply = await _both(supervisor, fast_hits, tenancy=True)

    assert reply.status == 401
    assert reply.json() == {"detail": "Authentification tenant requise."}
    assert supervisor.calls == []


async def test_the_authenticated_tenant_and_principal_reach_the_plugin(
    supervisor, fast_hits
):
    principal = {"sub": "u1", "tenant": "acme"}
    state = {"tenant_authenticated": True, "tenant_id": "acme", "principal": principal}

    reply = await _both(supervisor, fast_hits, tenancy=True, state=state)

    assert reply.status == 200
    assert supervisor.calls[-1][3:] == ("acme", principal)
    assert len(fast_hits) == 1


async def test_a_tenant_set_by_a_middleware_is_used_without_tenancy(
    supervisor, fast_hits
):
    reply = await _both(supervisor, fast_hits, state={"tenant_id": "posé"})

    assert supervisor.calls[-1][3:] == ("posé", None)
    assert reply.status == 200


class _Backend:
    def __init__(self, principal) -> None:
        self.principal = principal

    async def extract_token(self, request):
        return request.headers.get("authorization")

    async def decode_token(self, token):
        return self.principal

    async def has_permission(self, payload, permission) -> bool:
        return True


@pytest.fixture
def auth_backend():
    def register(principal):
        auth.register_auth_backend(_Backend(principal))

    yield register
    auth.unregister_auth_backend()


async def test_the_principal_of_the_auth_backend_binds_the_tenant(
    supervisor, fast_hits, auth_backend
):
    principal = {"sub": "u1", "tenant": "acme"}
    auth_backend(principal)
    headers = {**OK_HEADERS, "Authorization": "Bearer jeton"}

    reply = await _both(supervisor, fast_hits, headers=headers)

    assert reply.status == 200
    assert supervisor.calls[-1][3:] == ("acme", principal)


class _ScrubbingBackend(_Backend):
    """Retire le jeton du corps avant que le plugin ne le voie."""

    async def extract_token(self, request):
        body = await request.json()
        return body["payload"]["auth"].pop("token", None)


async def test_a_backend_that_edits_the_body_edits_what_the_plugin_receives(
    supervisor, fast_hits
):
    """
    La route valide l'objet JSON que la requête garde : un backend qui le
    modifie modifie donc la charge utile. Le chemin rapide doit lire ce même
    objet, pas une seconde analyse du corps.
    """
    auth.register_auth_backend(_ScrubbingBackend({"sub": "u1"}))
    try:
        reply = await _both(
            supervisor,
            fast_hits,
            body=b'{"payload": {"auth": {"token": "secret", "user": "u1"}}}',
        )
    finally:
        auth.unregister_auth_backend()

    assert reply.status == 200
    assert supervisor.calls[-1][2] == {"auth": {"user": "u1"}}
    assert len(fast_hits) == 1


async def test_an_invalid_tenant_in_the_principal_is_a_400(
    supervisor, fast_hits, auth_backend
):
    auth_backend({"sub": "u1", "tenant": "../../etc"})
    headers = {**OK_HEADERS, "Authorization": "Bearer jeton"}

    reply = await _both(supervisor, fast_hits, headers=headers)

    assert reply.status == 400
    assert supervisor.calls == []


# ── Quand le chemin rapide doit s'effacer ───────────────────────────────────


async def test_the_fast_path_is_active_with_the_installed_fastapi(
    supervisor, fast_hits
):
    """
    Le chemin rapide se désactive SEUL s'il ne reconnaît plus le gestionnaire de
    FastAPI (`_fast_call_provider`). Sans ce test, une montée de version de
    FastAPI le couperait en silence : tout resterait juste, mais lent.
    """
    reply = await _send(_app(supervisor))

    assert reply.status == 200
    assert len(fast_hits) == 1


async def test_the_switch_forces_the_original_route(supervisor, fast_hits):
    reply = await _send(_app(supervisor, fast=False))

    assert reply.status == 200
    assert fast_hits == []


def _refuse() -> None:
    raise HTTPException(status_code=403, detail="dépendance de l'application")


async def test_a_dependency_added_at_include_time_is_not_skipped(supervisor, fast_hits):
    """
    `include_router(dependencies=…)` ajoute une vérification que le chemin
    rapide ne connaît pas : il ne doit pas la sauter.
    """
    app = _app(supervisor, dependencies=[Depends(_refuse)])

    reply = await _send(app)

    assert reply.status == 403
    assert reply.json() == {"detail": "dépendance de l'application"}
    assert supervisor.calls == [] and fast_hits == []


async def test_an_application_wide_dependency_is_not_skipped(supervisor, fast_hits):
    app = _app(supervisor, app_kwargs={"dependencies": [Depends(_refuse)]})

    reply = await _send(app)

    assert reply.status == 403
    assert supervisor.calls == [] and fast_hits == []


async def test_a_harmless_extra_dependency_still_runs(supervisor, fast_hits):
    seen = []

    def audit() -> None:
        seen.append("vu")

    app = _app(supervisor, dependencies=[Depends(audit)])

    reply = await _send(app)

    assert reply.status == 200
    assert seen == ["vu"]
    assert fast_hits == []


async def test_dependency_overrides_are_honoured(supervisor, fast_hits):
    """Usage courant en test : neutraliser la clé d'API par `dependency_overrides`."""
    app = _app(supervisor)
    app.dependency_overrides[app.state.verify_api_key] = lambda: None

    reply = await _send(app, headers={"Content-Type": JSON})  # sans clé

    assert reply.status == 200
    assert fast_hits == []

    app.dependency_overrides.clear()
    assert (await _send(app, headers={"Content-Type": JSON})).status == 401
    assert (await _send(app)).status == 200
    assert len(fast_hits) == 1, "sans surcharge, le chemin rapide reprend"


class _IndentedJSON(JSONResponse):
    def render(self, content: Any) -> bytes:
        return json.dumps(content, indent=2).encode()


async def test_an_override_that_refuses_is_honoured_even_with_a_valid_key(
    supervisor, fast_hits
):
    """La surcharge remplace la vérification de xcore : une bonne clé ne suffit plus."""
    app = _app(supervisor)
    app.dependency_overrides[app.state.verify_api_key] = _refuse

    reply = await _send(app)  # clé valide, corps valide

    assert reply.status == 403
    assert supervisor.calls == [] and fast_hits == []


async def test_another_response_class_keeps_the_original_route(supervisor, fast_hits):
    """La réponse a alors une autre forme que celle que le chemin rapide écrit."""
    app = _app(supervisor, default_response_class=_IndentedJSON)

    reply = await _send(app)

    assert reply.status == 200
    assert b'\n  "plugin": "shop"' in reply.body, "rendue par la classe demandée"
    assert fast_hits == []


async def test_fastapi_telemetry_keeps_the_original_route(
    supervisor, fast_hits, monkeypatch
):
    """Quand FastAPI suit la requête, c'est sa route qui renseigne la télémétrie."""
    monkeypatch.setattr(router_mod, "_fastapi_telemetry", lambda: object())

    reply = await _send(_app(supervisor))

    assert reply.status == 200
    assert fast_hits == []


async def test_without_fastapi_telemetry_the_fast_path_serves(
    supervisor, fast_hits, monkeypatch
):
    monkeypatch.setattr(router_mod, "_fastapi_telemetry", None)

    assert (await _send(_app(supervisor))).status == 200
    assert len(fast_hits) == 1


@pytest.mark.parametrize("fast", [True, False])
async def test_the_route_class_of_the_router_still_applies(supervisor, fast_hits, fast):
    """`build_router(route_class=…)` vaut pour toutes les routes, celle d'appel comprise."""
    app = _app(supervisor, fast=fast, router_kwargs={"route_class": _StampingRoute})

    call = await _send(app)
    status = await _send(app, "/app/ipc/status", method="GET")

    assert (b"x-stamped", b"oui") in call.headers
    assert (b"x-stamped", b"oui") in status.headers
    assert call.status == 200
    assert fast_hits == [], "un gestionnaire enveloppé n'est pas court-circuité"


class _CreatedRoute(APIRoute):
    """Une classe de route qui change la route elle-même."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs["status_code"] = 201
        super().__init__(*args, **kwargs)


@pytest.mark.parametrize("fast", [True, False])
async def test_a_route_class_that_alters_the_route_is_obeyed(
    supervisor, fast_hits, fast
):
    app = _app(supervisor, fast=fast, router_kwargs={"route_class": _CreatedRoute})

    reply = await _send(app)

    assert reply.status == 201
    assert fast_hits == []


@pytest.mark.parametrize("fast", [True, False])
async def test_a_route_class_given_as_a_factory_is_accepted(
    supervisor, fast_hits, fast
):
    """`route_class` n'est pas forcément une classe : un `partial` passait avant."""
    import functools

    factory = functools.partial(_StampingRoute)
    app = _app(supervisor, fast=fast, router_kwargs={"route_class": factory})

    reply = await _send(app)

    assert reply.status == 200
    assert (b"x-stamped", b"oui") in reply.headers
    assert fast_hits == []


async def test_outside_a_fastapi_app_the_original_route_decides(supervisor, fast_hits):
    """
    Routeur monté dans une application Starlette nue : la route d'origine refuse
    de servir (il lui manque l'environnement de FastAPI). Le chemin rapide ne
    doit pas répondre à sa place.
    """
    from starlette.applications import Starlette
    from starlette.routing import Mount

    replies = []
    for fast in (False, True):
        router, _ = build_router(
            supervisor=supervisor,
            secret_key=KEY.encode(),
            server_key=b"s",
            prefix="/app",
            fast_call_route=fast,
        )
        replies.append(await _send(Starlette(routes=[Mount("", app=router)])))

    assert replies[0] == replies[1]
    assert replies[0].status == 500
    assert supervisor.calls == [] and fast_hits == []


def test_only_the_handler_of_the_call_route_is_replaced():
    """La garde lit un vrai gestionnaire FastAPI : endpoint et dépendances exacts."""

    async def endpoint() -> None: ...

    async def other() -> None: ...

    def extra() -> None: ...

    plain = APIRoute("/x", endpoint).get_route_handler()
    guarded = APIRoute(
        "/x", endpoint, dependencies=[Depends(extra)]
    ).get_route_handler()

    assert _fast_call_provider(plain, endpoint, []) == (True, None)
    assert _fast_call_provider(plain, other, []) == (False, None)
    assert _fast_call_provider(plain, endpoint, [extra]) == (False, None)
    assert _fast_call_provider(guarded, endpoint, [extra]) == (True, None)
    assert _fast_call_provider(guarded, endpoint, []) == (False, None)


def test_an_unknown_handler_is_never_replaced():
    async def endpoint() -> None: ...

    async def foreign(request) -> None: ...

    assert _fast_call_provider(foreign, endpoint, []) == (False, None)
    assert _fast_call_provider(None, endpoint, []) == (False, None)
    assert _fast_call_provider(len, endpoint, []) == (False, None)


# ── Ordre des routes ────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", RESERVED_ACTIONS)
async def test_reserved_actions_reach_their_admin_route(supervisor, name):
    """La route d'appel est déclarée la première : elle ne doit pas les prendre."""
    app = _app(supervisor)
    admin = {"X-Plugin-Key": ADMIN_KEY, "Content-Type": JSON}

    reply = await _send(app, f"/app/ipc/shop/{name}", headers=admin, body=b"")

    assert reply.status == 200
    getattr(supervisor, name).assert_awaited_once()
    assert supervisor.calls == []
    # Avec la clé ordinaire, c'est bien la route d'administration qui refuse.
    assert (await _send(app, f"/app/ipc/shop/{name}", body=b"")).status == 401


@pytest.mark.parametrize("name", RESERVED_ACTIONS)
async def test_a_reserved_action_followed_by_a_newline_is_still_reserved(
    supervisor, fast_hits, name
):
    """
    Le `$` du motif des routes d'administration accepte un saut de ligne final :
    "/shop/enable\\n" a toujours été leur chemin, pas une action de plugin.
    """
    admin = {"X-Plugin-Key": ADMIN_KEY, "Content-Type": JSON}
    path = f"/app/ipc/shop/{name}\n"

    for fast in (False, True):
        app = _app(supervisor, fast=fast)
        assert (await _send(app, path, headers=admin, body=b"")).status == 200
        assert (await _send(app, path, body=b"")).status == 401
    assert getattr(supervisor, name).await_count == 2
    assert supervisor.calls == [] and fast_hits == []


@pytest.mark.parametrize("action", ["enabled", "loader", "reload2", "x-load", "Enable"])
async def test_actions_that_only_look_reserved_are_plugin_actions(
    supervisor, fast_hits, action
):
    reply = await _send(_app(supervisor), f"/app/ipc/shop/{action}")

    assert reply.status == 200
    assert supervisor.calls[-1][:2] == ("shop", action)
    assert len(fast_hits) == 1


async def test_other_methods_and_routes_are_unchanged(supervisor):
    app = _app(supervisor)
    admin = {"X-Plugin-Key": ADMIN_KEY}

    assert (await _send(app, "/app/ipc/status", method="GET")).status == 200
    assert (await _send(app, "/app/ipc/registry", method="GET")).status == 200
    assert (await _send(app, CALL, method="GET")).status == 405
    unload = await _send(app, "/app/ipc/shop/unload", method="DELETE", headers=admin)
    assert unload.status == 200
    supervisor.unload.assert_awaited_once()
    # `unload` n'est une route d'administration qu'en DELETE : en POST c'est
    # une action de plugin comme une autre, avant comme après.
    assert (await _send(app, "/app/ipc/shop/unload")).status == 200
    assert supervisor.calls[-1][:2] == ("shop", "unload")


def _router(supervisor, **kwargs):
    router, _ = build_router(
        supervisor=supervisor, secret_key=b"k", server_key=b"s", prefix="/app", **kwargs
    )
    return router


def test_every_admin_post_route_is_a_reserved_action(supervisor):
    """
    Une route POST /{plugin_name}/<nom> ajoutée sans son nom dans
    RESERVED_ACTIONS serait prise par la route d'appel, essayée avant elle.
    """
    router = _router(supervisor)
    literal = [
        route.path.rsplit("/", 1)[1]
        for route in router.routes
        if "POST" in route.methods
        and route.path.startswith("/app/ipc/{plugin_name}/")
        and "{" not in route.path.rsplit("/", 1)[1]
    ]

    assert sorted(literal) == sorted(RESERVED_ACTIONS)


def _names(router) -> list[str]:
    return [route.endpoint.__name__ for route in router.routes]


def test_the_call_route_is_tried_first(supervisor):
    names = _names(_router(supervisor))

    assert names[0] == "call_plugin"
    assert names.count("call_plugin") == 1, "une seule route d'appel"


@pytest.mark.parametrize(
    "kwargs",
    [{"fast_call_route": False}, {"route_class": _StampingRoute}],
    ids=["interrupteur coupé", "classe de route de l'appelant"],
)
def test_without_the_fast_path_the_router_is_the_historical_one(supervisor, kwargs):
    """Route d'appel à sa place d'origine, après les routes d'administration."""
    router = _router(supervisor, **kwargs)
    names = _names(router)

    assert names.index("call_plugin") == names.index("load_plugin") + 1
    assert names.count("call_plugin") == 1
    call = router.routes[names.index("call_plugin")]
    assert type(call) is router.route_class


def test_the_route_path_seen_by_tooling_does_not_change(supervisor):
    """Métriques et traces étiquettent par `route.path` : pas de convertisseur dedans."""
    from starlette import convertors

    for kwargs in ({}, {"fast_call_route": False}):
        router = _router(supervisor, **kwargs)
        (call,) = [r for r in router.routes if r.endpoint.__name__ == "call_plugin"]
        assert call.path == "/app/ipc/{plugin_name}/{action}"
        assert call.include_in_schema is True
    assert set(convertors.CONVERTOR_TYPES) == {"str", "path", "int", "float", "uuid"}


def test_the_openapi_schema_only_changes_the_order_of_paths(supervisor):
    """
    Même schéma avec et sans le chemin rapide. Seul l'ordre des chemins diffère :
    la route d'appel, essayée la première, est aussi listée la première.
    """
    fast = _app(supervisor, fast=True).openapi()
    legacy = _app(supervisor, fast=False).openapi()
    call = "/app/ipc/{plugin_name}/{action}"

    assert fast == legacy
    assert sorted(fast["paths"]) == sorted(legacy["paths"])
    assert list(fast["paths"])[0] == call
    assert list(legacy["paths"]).index(call) == 5
    assert [p for p in fast["paths"] if p != call] == [
        p for p in legacy["paths"] if p != call
    ]
    operation = fast["paths"][call]["post"]
    assert operation["summary"] == "Call Plugin"
    assert "requestBody" in operation and "422" in operation["responses"]


# ── Différentiel aléatoire ──────────────────────────────────────────────────


def _random_json(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.randrange(8 if depth < 3 else 5)
    if kind == 0:
        return rng.choice([None, True, False])
    if kind == 1:
        return rng.randrange(-(10**12), 10**12)
    if kind == 2:
        return rng.uniform(-1e9, 1e9)
    if kind in (3, 4):
        alphabet = "abc éà☀\"\\\n\t/<>&'"
        return "".join(rng.choice(alphabet) for _ in range(rng.randrange(8)))
    if kind in (5, 6):
        return [_random_json(rng, depth + 1) for _ in range(rng.randrange(4))]
    return {
        f"k{rng.randrange(6)}": _random_json(rng, depth + 1)
        for _ in range(rng.randrange(4))
    }


def _random_request(rng: random.Random) -> dict:
    roll = rng.random()
    if roll < 0.55:
        body: Any = {"payload": {"v": _random_json(rng)}}
    elif roll < 0.75:
        body = _random_json(rng)  # souvent invalide comme corps
    elif roll < 0.85:
        body = {"payload": _random_json(rng)}
    else:
        body = None
    raw = (
        rng.choice([b"", b"{", b'{"payload":'])
        if body is None
        else json.dumps(body, ensure_ascii=rng.random() < 0.5).encode()
    )
    headers = {}
    if rng.random() < 0.9:
        headers["X-Plugin-Key"] = KEY if rng.random() < 0.85 else "fausse"
    if rng.random() < 0.92:
        headers["Content-Type"] = rng.choice(
            [JSON, JSON, JSON, "application/json; charset=utf-8", "text/plain"]
        )
    return {"body": raw, "headers": headers}


def _random_result(rng: random.Random) -> Any:
    roll = rng.random()
    if roll < 0.6:
        return {"status": rng.choice(["ok", "ok", "error"]), "data": _random_json(rng)}
    if roll < 0.75:
        return rng.choice(EXOTIC_RESULTS)
    if roll < 0.85:
        return {"status": "error", "code": "not_found", "msg": "absent"}
    return rng.choice([None, {}, {"status": 3}, [1], {"status": "ok", "o": object()}])


async def test_fast_path_matches_the_original_route_on_random_traffic(supervisor):
    """1 500 requêtes tirées au hasard, valides ou non : même réponse des deux côtés."""
    rng = random.Random(20261224)
    legacy_app = _app(supervisor, fast=False)
    fast_app = _app(supervisor, fast=True)
    statuses: dict[int, int] = {}

    for index in range(1500):
        request = _random_request(rng)
        supervisor.result = _random_result(rng)
        path = f"/app/ipc/p{rng.randrange(3)}/{rng.choice(['run', 'enabled', 'x'])}"

        before = len(supervisor.calls)
        expected = await _send(legacy_app, path, **request)
        legacy_calls = supervisor.calls[before:]
        before = len(supervisor.calls)
        got = await _send(fast_app, path, **request)

        assert got == expected, (index, request, supervisor.result)
        assert supervisor.calls[before:] == legacy_calls, (index, request)
        statuses[got.status] = statuses.get(got.status, 0) + 1

    # Le tirage couvre bien les familles de réponses, pas seulement le succès.
    assert set(statuses) >= {200, 401, 404, 422, 500}, statuses
    assert statuses[200] > 300


# ── Configuration ───────────────────────────────────────────────────────────


def test_the_switch_is_read_from_the_configuration():
    from xcore.configurations.loader import ConfigLoader
    from xcore.configurations.sections import AppConfig

    assert AppConfig().fast_call_route is True
    assert ConfigLoader._parse_app({}).fast_call_route is True
    assert ConfigLoader._parse_app({"fast_call_route": False}).fast_call_route is False


@pytest.mark.parametrize(
    "written, expected",
    [
        ("false", False),
        ("False", False),
        (" off ", False),
        ("0", False),
        ("no", False),
        ("true", True),
        ("1", True),
        ("on", True),
        (True, True),
        (False, False),
        ("n'importe quoi", True),  # illisible : la valeur par défaut
        (None, True),
    ],
)
def test_the_switch_written_as_a_string_is_understood(written, expected):
    """
    `fast_call_route: "${XCORE_FAST}"` arrive en chaîne. Toute chaîne non vide
    étant vraie, "false" laissait l'interrupteur enclenché.
    """
    from xcore.configurations.loader import ConfigLoader

    config = ConfigLoader._parse_app({"fast_call_route": written})

    assert config.fast_call_route is expected
