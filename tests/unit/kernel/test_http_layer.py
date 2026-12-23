"""Couche HTTP — ce que coûtait une requête vers un plugin, et ce qui ne doit pas revenir.

Mesuré avant correctif sur `POST /…/ipc/{plugin}/{action}` : ~17 ms par requête,
dont ~15 ms pour dériver la clé d'API reçue par PBKDF2 (100 000 itérations,
synchrone dans la boucle d'événements) et ~70 % du reste dans deux
`BaseHTTPMiddleware`. L'appel noyau lui-même : ~0,02 ms.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from opentelemetry import trace as otel_trace
from starlette.middleware.base import BaseHTTPMiddleware

from xcore.configurations.sections import TenancyConfig
from xcore.kernel.api import router as router_module
from xcore.kernel.api.router import _ExpectedKey, build_router
from xcore.kernel.observability.http_middleware import TraceContextMiddleware
from xcore.kernel.tenancy.middleware import TenantMiddleware

SECRET = b"test-secret"
SERVER = b"test-server-key"


def _supervisor():
    supervisor = MagicMock()
    supervisor.call = AsyncMock(return_value={"status": "ok", "msg": "pong"})
    return supervisor


def _ipc_app(**kwargs):
    app = FastAPI()
    router, _ = build_router(
        _supervisor(), secret_key=SECRET, server_key=SERVER, **kwargs
    )
    app.include_router(router)
    return app


def _post(app, key: str | None):
    headers = {} if key is None else {"X-Plugin-Key": key}
    return TestClient(app, raise_server_exceptions=False).post(
        "/ipc/myplugin/ping", json={"payload": {}}, headers=headers
    )


# ── Clé d'API ───────────────────────────────────────────────────────────────


class TestApiKeyCheck:
    def test_no_slow_derivation_on_the_request_path(self, monkeypatch):
        """
        Ni au démarrage ni par requête : avant, chaque requête — clé valide ou
        non — coûtait un PBKDF2 complet, ~15 ms de CPU synchrone.
        """

        def _forbidden(*args, **kwargs):
            raise AssertionError("PBKDF2 ne doit plus servir à vérifier une requête")

        monkeypatch.setattr(hashlib, "pbkdf2_hmac", _forbidden)
        app = _ipc_app()

        assert _post(app, "test-secret").status_code == 200
        assert _post(app, "wrong").status_code == 401

    def test_no_hashing_at_all_on_the_request_path(self, monkeypatch):
        """
        La clé reçue est comparée directement à la clé attendue : ni PBKDF2 ni
        empreinte rapide. Le routeur ne voit plus de `hashlib`, et de `hmac`
        que la comparaison à temps constant.
        """

        class _NoHashing:
            def __getattr__(self, name):
                raise AssertionError(f"hachage sur le chemin d'une requête : {name}")

        monkeypatch.setattr(router_module, "hashlib", _NoHashing())
        monkeypatch.setattr(
            router_module,
            "hmac",
            types.SimpleNamespace(compare_digest=hmac.compare_digest),
        )
        app = _ipc_app(admin_key=b"admin-secret")
        client = TestClient(app, raise_server_exceptions=False)

        assert _post(app, "test-secret").status_code == 200
        assert _post(app, "wrong").status_code == 401
        assert (
            client.post(
                "/ipc/myplugin/reload", headers={"X-Plugin-Key": "wrong"}
            ).status_code
            == 401
        )

    def test_valid_key_is_accepted(self):
        assert _post(_ipc_app(), "test-secret").status_code == 200

    @pytest.mark.parametrize(
        "key",
        [
            "wrong",
            "test-secre",  # préfixe de la bonne clé
            "test-secret ",  # bonne clé + un caractère
            "TEST-SECRET",
            "",
            "test-secret" + "x" * 4096,  # plus longue que la largeur comparée
        ],
    )
    def test_any_other_key_is_refused(self, key):
        assert _post(_ipc_app(), key).status_code == 401

    def test_missing_key_is_refused(self):
        assert _post(_ipc_app(), None).status_code == 401

    def test_admin_routes_still_require_the_admin_key_when_one_is_set(self):
        app = _ipc_app(admin_key=b"admin-secret")
        client = TestClient(app, raise_server_exceptions=False)

        with_call_key = client.post(
            "/ipc/myplugin/reload", headers={"X-Plugin-Key": "test-secret"}
        )
        with_admin_key = client.post(
            "/ipc/myplugin/reload", headers={"X-Plugin-Key": "admin-secret"}
        )

        assert with_call_key.status_code == 401
        assert with_admin_key.status_code != 401

    def test_missing_server_key_is_still_an_error(self):
        with pytest.raises(ValueError):
            build_router(_supervisor(), secret_key=SECRET, server_key=None)


class TestExpectedKey:
    """La comparaison directe : exacte, à largeur fixe, sans sortie anticipée."""

    @pytest.mark.parametrize(
        "key, candidate",
        [
            ("test-secret", "test-secret"),
            (b"test-secret", "test-secret"),
            ("test-secret", b"test-secret"),
            ("clé", "clé".encode()),
            (b"abc\0", b"abc\0"),  # une clé peut finir par un octet nul
            ("k" * 256, "k" * 256),  # exactement la largeur comparée
            ("k" * 2000, "k" * 2000),  # plus longue que la largeur comparée
        ],
    )
    def test_the_key_itself_matches(self, key, candidate):
        assert _ExpectedKey(key).matches(candidate) is True

    @pytest.mark.parametrize(
        "key, candidate",
        [
            ("test-secret", "test-secre"),  # préfixe
            ("test-secret", "test-secret "),  # un caractère de plus
            ("test-secret", "est-secret"),  # suffixe
            ("test-secret", "TEST-SECRET"),
            ("test-secret", ""),
            ("test-secret", None),
            ("test-secret", b"test-secret\0"),  # le complément n'est pas la clé
            ("test-secret", b"\0test-secret"),
            (b"abc\0", b"abc"),
            (b"abc\0", b"abc\0\0"),
            ("k" * 256, "k" * 257),  # la troncature n'est pas la clé
            ("k" * 256, "k" * 255),
            ("k" * 2000, "k" * 1999),
            ("k" * 2000, "k" * 2001),
            ("k" * 2000, "k" * 256),
            ("", "x"),
            (None, "x"),
        ],
    )
    def test_anything_else_does_not_match(self, key, candidate):
        assert _ExpectedKey(key).matches(candidate) is False

    def test_matches_is_exactly_equality_exhaustively(self, monkeypatch):
        """
        Largeur ramenée à 3 octets pour que toutes les longueurs de 0 à 5 la
        chevauchent, puis TOUTES les paires de chaînes sur {a, b, NUL} : la
        comparaison rend vrai si, et seulement si, les deux clés sont égales.
        Troncature et complément ne font donc accepter aucune autre clé.
        """
        monkeypatch.setattr(router_module, "_KEY_COMPARE_WIDTH", 3)
        strings = [
            bytes(t) for n in range(6) for t in itertools.product(b"ab\0", repeat=n)
        ]
        assert len(strings) == 364

        wrong = [
            (key, candidate)
            for key in strings
            for expected in [_ExpectedKey(key)]
            for candidate in strings
            if expected.matches(candidate) != (candidate == key)
        ]

        assert wrong == []

    @pytest.mark.parametrize("key_length", [0, 11, 256, 2000])
    def test_the_comparison_always_runs_on_the_same_width(
        self, monkeypatch, key_length
    ):
        """
        Quelle que soit la clé reçue — vide, courte, démesurée — une seule
        comparaison, toujours sur autant d'octets : le temps ne dépend ni de la
        clé reçue ni de la longueur de la clé attendue (tant que celle-ci tient
        dans la largeur). Aucune sortie anticipée.
        """
        seen = []

        def _spy(a, b):
            seen.append((len(a), len(b)))
            return hmac.compare_digest(a, b)

        monkeypatch.setattr(
            router_module, "hmac", types.SimpleNamespace(compare_digest=_spy)
        )
        expected = _ExpectedKey("k" * key_length)
        candidates = ["", "k", "k" * 11, "k" * 256, "k" * 257, "k" * 2000, "k" * 9000]

        for candidate in candidates:
            expected.matches(candidate)

        width = max(256, key_length)
        assert seen == [(width, width)] * len(candidates)

    def test_keys_of_ordinary_length_share_one_width(self):
        """Deux clés de longueurs différentes sont comparées sur la même largeur."""
        assert _ExpectedKey("a")._width == _ExpectedKey("a" * 200)._width == 256


# ── Middlewares ASGI purs ───────────────────────────────────────────────────


@pytest.mark.parametrize("middleware", [TraceContextMiddleware, TenantMiddleware])
def test_http_middlewares_are_not_base_http_middlewares(middleware):
    """
    `BaseHTTPMiddleware` crée un groupe de tâches et des flux mémoire par
    requête : à eux deux, ces middlewares pesaient ~70 % d'une requête.
    """
    assert not issubclass(middleware, BaseHTTPMiddleware)


@pytest.mark.parametrize("middleware", [TraceContextMiddleware, TenantMiddleware])
async def test_non_http_scopes_pass_straight_through(middleware):
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    for scope_type in ("websocket", "lifespan"):
        await middleware(app)({"type": scope_type}, None, None)

    assert seen == ["websocket", "lifespan"]


def _app_with(*middlewares):
    app = FastAPI()
    for cls, kwargs in middlewares:
        app.add_middleware(cls, **kwargs)
    return app


def test_the_endpoint_runs_in_the_same_task_as_the_middlewares():
    """Pas de tâche fille : c'était tout le coût de `BaseHTTPMiddleware`."""
    tasks = {}

    class _Probe:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                tasks["outer"] = asyncio.current_task()
            await self.app(scope, receive, send)

    app = _app_with((TenantMiddleware, {}), (TraceContextMiddleware, {}), (_Probe, {}))

    @app.get("/")
    async def _endpoint():
        tasks["endpoint"] = asyncio.current_task()
        return {"ok": True}

    assert TestClient(app).get("/").status_code == 200
    assert tasks["endpoint"] is tasks["outer"]


def test_streaming_responses_still_stream():
    app = _app_with((TenantMiddleware, {}), (TraceContextMiddleware, {}))

    @app.get("/stream")
    async def _stream():
        async def chunks():
            for part in (b"a", b"b", b"c"):
                yield part

        return StreamingResponse(chunks())

    assert TestClient(app).get("/stream").content == b"abc"


def test_an_endpoint_error_still_surfaces_as_a_500():
    app = _app_with((TenantMiddleware, {}), (TraceContextMiddleware, {}))

    @app.get("/boom")
    async def _boom():
        raise RuntimeError("boom")

    assert (
        TestClient(app, raise_server_exceptions=False).get("/boom").status_code == 500
    )


# ── TraceContextMiddleware ──────────────────────────────────────────────────


def _trace_app():
    app = _app_with((TraceContextMiddleware, {}))

    @app.get("/trace")
    async def _trace():
        ctx = otel_trace.get_current_span().get_span_context()
        return {"trace_id": format(ctx.trace_id, "032x"), "valid": ctx.is_valid}

    return app


def test_incoming_traceparent_becomes_the_active_context():
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    resp = TestClient(_trace_app()).get(
        "/trace", headers={"traceparent": f"00-{trace_id}-00f067aa0ba902b7-01"}
    )
    assert resp.json() == {"trace_id": trace_id, "valid": True}


def test_without_trace_headers_no_context_is_attached():
    with patch(
        "xcore.kernel.observability.http_middleware.otel_context.attach"
    ) as attach:
        resp = TestClient(_trace_app()).get("/trace")

    assert resp.json()["valid"] is False
    attach.assert_not_called()


# ── TenantMiddleware ────────────────────────────────────────────────────────


def _tenant_app(principal_resolver):
    app = _app_with(
        (TenantMiddleware, {"config": TenancyConfig(enabled=True, default_tenant="d")})
    )

    @app.post("/echo")
    async def _echo(request: Request):
        return {
            "tenant": request.state.tenant_id,
            "authenticated": request.state.tenant_authenticated,
            "body": (await request.body()).decode(),
        }

    return app, patch(
        "xcore.kernel.tenancy.middleware.resolve_principal_from_request",
        new=principal_resolver,
    )


def test_tenant_state_reaches_the_endpoint():
    app, resolver = _tenant_app(AsyncMock(return_value={"tenant": "acme"}))
    with resolver:
        resp = TestClient(app).post("/echo", content=b"hello")

    assert resp.json() == {"tenant": "acme", "authenticated": True, "body": "hello"}


def test_a_refusal_is_sent_without_calling_the_endpoint():
    app, resolver = _tenant_app(AsyncMock(return_value=None))
    with resolver:
        resp = TestClient(app).post("/echo", content=b"hello")

    assert resp.status_code == 401
    assert resp.json()["error"] == "authentication_required"


def test_the_endpoint_still_gets_the_body_after_the_auth_backend_read_it():
    """
    Un backend d'authentification peut lire le corps pour en tirer son jeton :
    l'endpoint doit quand même le recevoir, comme avec `BaseHTTPMiddleware`.
    """

    async def _reads_body(request):
        await request.body()
        return {"tenant": "acme"}

    app, resolver = _tenant_app(_reads_body)
    with resolver:
        resp = TestClient(app).post("/echo", content=b"signed-payload")

    assert resp.json()["body"] == "signed-payload"


def test_tenant_context_is_reset_after_the_request():
    from xcore.kernel.tenancy.services import _current_tenant_id

    before = _current_tenant_id.get()
    app, resolver = _tenant_app(AsyncMock(return_value={"tenant": "acme"}))
    with resolver:
        TestClient(app).post("/echo", content=b"x")

    assert _current_tenant_id.get() == before
