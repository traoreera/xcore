"""Couche HTTP — ce que coûtait une requête vers un plugin, et ce qui ne doit pas revenir.

Mesuré avant correctif sur `POST /…/ipc/{plugin}/{action}` : ~17 ms par requête,
dont ~15 ms pour dériver la clé d'API reçue par PBKDF2 (100 000 itérations,
synchrone dans la boucle d'événements) et ~70 % du reste dans deux
`BaseHTTPMiddleware`. L'appel noyau lui-même : ~0,02 ms.
"""

from __future__ import annotations

import asyncio
import hashlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from opentelemetry import trace as otel_trace
from starlette.middleware.base import BaseHTTPMiddleware

from xcore.configurations.sections import TenancyConfig
from xcore.kernel.api.router import _key_digest, build_router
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

    def test_digest_has_a_fixed_length_whatever_the_key(self):
        """Comparer deux empreintes de même longueur ne révèle pas celle de la clé."""
        lengths = {len(_key_digest(k, SERVER)) for k in ("", "a", "x" * 4096, None)}
        assert lengths == {32}

    def test_digest_depends_on_the_server_key(self):
        assert _key_digest("k", b"server-a") != _key_digest("k", b"server-b")

    def test_str_and_bytes_keys_are_equivalent(self):
        assert _key_digest("clé", "sel") == _key_digest("clé".encode(), b"sel")

    def test_missing_server_key_is_still_an_error(self):
        with pytest.raises(ValueError):
            _key_digest("k", None)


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
