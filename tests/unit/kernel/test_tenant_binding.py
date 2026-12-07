"""Le tenant du principal authentifié prime sur X-Tenant-ID (anti-IDOR)."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from xcore.kernel.api.auth import principal_tenant
from xcore.kernel.api.router import build_router


def _principal(**kw):
    return {"sub": "user-1", **kw}


class TestPrincipalTenant:
    def test_tenant_claim(self):
        assert principal_tenant(_principal(tenant="acme")) == "acme"

    def test_user_tenant_fallback(self):
        assert principal_tenant(_principal(user={"tenant": "acme"})) == "acme"

    def test_claim_wins_over_user(self):
        p = _principal(tenant="acme", user={"tenant": "other"})
        assert principal_tenant(p) == "acme"

    def test_no_claim_returns_none(self):
        assert principal_tenant(_principal()) is None
        assert principal_tenant(None) is None

    def test_empty_values_return_none(self):
        assert principal_tenant(_principal(tenant="", user={"tenant": ""})) is None


def _app_with_tenant(supervisor):
    app = FastAPI()

    @app.middleware("http")
    async def _tenant(request: Request, call_next):
        request.state.tenant_id = request.headers.get("X-Tenant-ID", "default")
        return await call_next(request)

    router, _ = build_router(supervisor, secret_key=b"k", server_key=b"s")
    app.include_router(router)
    return app


def _supervisor():
    from unittest.mock import MagicMock

    sup = MagicMock()
    sup.call = AsyncMock(return_value={"status": "ok", "result": "pong"})
    return sup


class TestTenantBinding:
    headers = {"X-Plugin-Key": "k"}

    def _post(self, app, headers=None):
        return TestClient(app, raise_server_exceptions=False).post(
            "/ipc/plugin/ping",
            json={"payload": {}},
            headers={**self.headers, **(headers or {})},
        )

    def test_principal_tenant_overrides_header(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with patch(
            "xcore.kernel.api.auth.resolve_principal_from_request",
            new=AsyncMock(return_value=_principal(tenant="acme")),
        ):
            resp = self._post(app, {"X-Tenant-ID": "victime"})
        assert resp.status_code == 200
        assert sup.call.await_args.kwargs["tenant_id"] == "acme"

    def test_user_tenant_fallback_overrides_header(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with patch(
            "xcore.kernel.api.auth.resolve_principal_from_request",
            new=AsyncMock(return_value=_principal(user={"tenant": "acme"})),
        ):
            resp = self._post(app, {"X-Tenant-ID": "victime"})
        assert resp.status_code == 200
        assert sup.call.await_args.kwargs["tenant_id"] == "acme"

    def test_header_used_without_principal(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with patch(
            "xcore.kernel.api.auth.resolve_principal_from_request",
            new=AsyncMock(return_value=None),
        ):
            resp = self._post(app, {"X-Tenant-ID": "acme"})
        assert resp.status_code == 200
        assert sup.call.await_args.kwargs["tenant_id"] == "acme"

    def test_header_used_when_principal_has_no_tenant(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with patch(
            "xcore.kernel.api.auth.resolve_principal_from_request",
            new=AsyncMock(return_value=_principal()),
        ):
            resp = self._post(app, {"X-Tenant-ID": "acme"})
        assert resp.status_code == 200
        assert sup.call.await_args.kwargs["tenant_id"] == "acme"

    def test_invalid_principal_tenant_rejected(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with patch(
            "xcore.kernel.api.auth.resolve_principal_from_request",
            new=AsyncMock(return_value=_principal(tenant="bad tenant!")),
        ):
            resp = self._post(app)
        assert resp.status_code == 400
        sup.call.assert_not_awaited()
