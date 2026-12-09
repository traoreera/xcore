"""Le tenant de chaque requête est lié au principal authentifié."""

import asyncio
from contextlib import ExitStack, contextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from xcore import Xcore
from xcore.configurations.sections import TenancyConfig
from xcore.kernel.api.auth import principal_tenant
from xcore.kernel.api.router import build_router
from xcore.kernel.tenancy.middleware import TenantMiddleware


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
    app.add_middleware(
        TenantMiddleware,
        config=TenancyConfig(enabled=True, default_tenant="default"),
    )

    router, _ = build_router(
        supervisor,
        secret_key=b"k",
        server_key=b"s",
        tenancy_enabled=True,
    )
    app.include_router(router)
    return app


def _supervisor():
    from unittest.mock import MagicMock

    sup = MagicMock()
    sup.call = AsyncMock(return_value={"status": "ok", "result": "pong"})
    return sup


@contextmanager
def _resolved_principal(principal):
    resolver = AsyncMock(return_value=principal)
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "xcore.kernel.api.auth.resolve_principal_from_request",
                new=resolver,
            )
        )
        stack.enter_context(
            patch(
                "xcore.kernel.tenancy.middleware.resolve_principal_from_request",
                new=resolver,
                create=True,
            )
        )
        yield


class TestTenantBinding:
    headers = {"X-Plugin-Key": "k"}

    def _post(self, app, headers=None):
        return TestClient(app, raise_server_exceptions=False).post(
            "/ipc/plugin/ping",
            json={"payload": {}},
            headers={**self.headers, **(headers or {})},
        )

    def test_different_requested_tenant_is_rejected(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with _resolved_principal(_principal(tenant="acme")):
            resp = self._post(app, {"X-Tenant-ID": "victime"})
        assert resp.status_code == 403
        sup.call.assert_not_awaited()

    def test_user_tenant_fallback_mismatch_is_rejected(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with _resolved_principal(_principal(user={"tenant": "acme"})):
            resp = self._post(app, {"X-Tenant-ID": "victime"})
        assert resp.status_code == 403
        sup.call.assert_not_awaited()

    def test_request_without_principal_is_rejected(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with _resolved_principal(None):
            resp = self._post(app, {"X-Tenant-ID": "acme"})
        assert resp.status_code == 401
        sup.call.assert_not_awaited()

    def test_principal_without_tenant_claim_is_rejected(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with _resolved_principal(_principal()):
            resp = self._post(app, {"X-Tenant-ID": "acme"})
        assert resp.status_code == 403
        sup.call.assert_not_awaited()

    def test_matching_principal_and_header_are_dispatched(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        principal = _principal(tenant="acme")
        with _resolved_principal(principal):
            resp = self._post(app, {"X-Tenant-ID": "acme"})
        assert resp.status_code == 200
        assert sup.call.await_args.kwargs["tenant_id"] == "acme"
        assert sup.call.await_args.kwargs["principal"] == principal

    def test_principal_tenant_is_used_when_no_tenant_is_selected(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with _resolved_principal(_principal(tenant="acme")):
            resp = self._post(app)
        assert resp.status_code == 200
        assert sup.call.await_args.kwargs["tenant_id"] == "acme"

    def test_invalid_principal_tenant_rejected(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with _resolved_principal(_principal(tenant="bad tenant!")):
            resp = self._post(app)
        assert resp.status_code == 400
        sup.call.assert_not_awaited()

    def test_non_string_principal_tenant_rejected(self):
        sup = _supervisor()
        app = _app_with_tenant(sup)
        with _resolved_principal(_principal(tenant=123)):
            resp = self._post(app)
        assert resp.status_code == 400
        sup.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_mounted_plugin_routes_keep_concurrent_request_contexts_isolated():
    from xcore.kernel.api.auth import get_current_principal
    from xcore.kernel.tenancy.services import _current_tenant_id

    app = FastAPI()
    app.add_middleware(
        TenantMiddleware,
        config=TenancyConfig(enabled=True, default_tenant="default"),
    )
    router = APIRouter()
    both_entered = asyncio.Event()
    entered = 0

    async def whoami():
        nonlocal entered
        tenant = _current_tenant_id.get()
        principal = get_current_principal()
        entered += 1
        if entered == 2:
            both_entered.set()
        await both_entered.wait()
        return {"tenant": tenant, "principal": principal["sub"]}

    router.add_api_route("/whoami", whoami, methods=["GET"])
    app.add_api_route("/host/whoami", whoami, methods=["GET"])

    xcore = object.__new__(Xcore)
    xcore._plugin_routes = {}
    xcore._mount_plugin_router(app, "context", router, "/plugins", [])

    async def resolve_principal(request):
        tenant = request.headers["authorization"].removeprefix("Bearer ")
        return _principal(sub=tenant, tenant=tenant)

    with patch(
        "xcore.kernel.tenancy.middleware.resolve_principal_from_request",
        new=AsyncMock(side_effect=resolve_principal),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            acme, beta = await asyncio.gather(
                client.get(
                    "/plugins/context/whoami",
                    headers={"Authorization": "Bearer acme", "X-Tenant-ID": "acme"},
                ),
                client.get(
                    "/plugins/context/whoami",
                    headers={"Authorization": "Bearer beta", "X-Tenant-ID": "beta"},
                ),
            )
            host = await client.get(
                "/host/whoami",
                headers={"Authorization": "Bearer acme", "X-Tenant-ID": "acme"},
            )

    assert acme.json() == {"tenant": "acme", "principal": "acme"}
    assert beta.json() == {"tenant": "beta", "principal": "beta"}
    assert host.json() == {"tenant": "acme", "principal": "acme"}
