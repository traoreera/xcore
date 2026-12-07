"""Tests for PermissionMiddleware, RateLimitMiddleware, MiddlewareRegistry."""

import pytest
from unittest.mock import AsyncMock, MagicMock


class TestPermissionMiddleware:
    @pytest.mark.asyncio
    async def test_permission_denied(self):
        from xcore.kernel.middlewares.permissions import PermissionMiddleware
        from xcore.kernel.permissions.engine import PermissionDenied

        perms = MagicMock()
        perms.check.side_effect = PermissionDenied("not allowed")
        mw = PermissionMiddleware(perms)

        next_call = AsyncMock()
        result = await mw("myplugin", "delete", {}, next_call, MagicMock())
        assert result["status"] == "error"
        assert result["code"] == "permission_denied"
        next_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_permission_allowed(self):
        from xcore.kernel.middlewares.permissions import PermissionMiddleware

        perms = MagicMock()
        perms.check.return_value = None  # no exception
        mw = PermissionMiddleware(perms)

        next_call = AsyncMock(return_value={"status": "ok"})
        handler = MagicMock()
        result = await mw("myplugin", "read", {}, next_call, handler)
        assert result["status"] == "ok"
        next_call.assert_called_once()

    @pytest.mark.asyncio
    async def test_permission_with_resource_kwarg(self):
        from xcore.kernel.middlewares.permissions import PermissionMiddleware

        perms = MagicMock()
        mw = PermissionMiddleware(perms)
        next_call = AsyncMock(return_value={"status": "ok"})
        await mw(
            "plugin", "action", {}, next_call, MagicMock(), resource="custom_resource"
        )
        perms.check.assert_called_once_with("plugin", "custom_resource", "execute")


class TestRateLimitMiddleware:
    @pytest.mark.asyncio
    async def test_rate_limit_exceeded(self):
        from xcore.kernel.middlewares.ratelimit import RateLimitMiddleware
        from xcore.kernel.sandbox.limits import RateLimitExceeded

        rate = MagicMock()
        rate.check.side_effect = RateLimitExceeded("too many")
        mw = RateLimitMiddleware(rate)

        next_call = AsyncMock()
        result = await mw("plugin", "action", {}, next_call, MagicMock())
        assert result["status"] == "error"
        assert result["code"] == "rate_limit_exceeded"
        next_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_rate_limit_ok(self):
        from xcore.kernel.middlewares.ratelimit import RateLimitMiddleware

        rate = MagicMock()
        rate.check.return_value = None
        mw = RateLimitMiddleware(rate)

        next_call = AsyncMock(return_value={"status": "ok"})
        result = await mw("plugin", "action", {}, next_call, MagicMock())
        assert result["status"] == "ok"


class TestAuthResolverMiddleware:
    @pytest.mark.asyncio
    async def test_principal_already_resolved_skips_backend(self, monkeypatch):
        from xcore.kernel.middlewares.auth_resolver import AuthResolverMiddleware

        backend = MagicMock()
        monkeypatch.setattr(
            "xcore.kernel.middlewares.auth_resolver.get_auth_backend",
            lambda: backend,
        )
        mw = AuthResolverMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        await mw(
            "plugin", "action", {}, next_call, MagicMock(), principal={"sub": "u1"}
        )

        backend.decode_token.assert_not_called()
        assert next_call.call_args.kwargs["principal"] == {"sub": "u1"}

    @pytest.mark.asyncio
    async def test_token_resolved_via_backend(self, monkeypatch):
        from xcore.kernel.middlewares.auth_resolver import AuthResolverMiddleware

        backend = MagicMock()
        backend.decode_token = AsyncMock(return_value={"sub": "u1", "roles": ["admin"]})
        monkeypatch.setattr(
            "xcore.kernel.middlewares.auth_resolver.get_auth_backend",
            lambda: backend,
        )
        mw = AuthResolverMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        await mw("plugin", "action", {}, next_call, MagicMock(), token="tok123")

        backend.decode_token.assert_awaited_once_with("tok123")
        kwargs = next_call.call_args.kwargs
        assert kwargs["principal"] == {"sub": "u1", "roles": ["admin"]}
        assert "token" not in kwargs

    @pytest.mark.asyncio
    async def test_no_backend_registered_yields_no_principal(self, monkeypatch):
        from xcore.kernel.middlewares.auth_resolver import AuthResolverMiddleware

        monkeypatch.setattr(
            "xcore.kernel.middlewares.auth_resolver.get_auth_backend",
            lambda: None,
        )
        mw = AuthResolverMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        await mw("plugin", "action", {}, next_call, MagicMock(), token="tok123")

        assert next_call.call_args.kwargs["principal"] is None

    @pytest.mark.asyncio
    async def test_decode_token_exception_is_swallowed(self, monkeypatch):
        from xcore.kernel.middlewares.auth_resolver import AuthResolverMiddleware

        backend = MagicMock()
        backend.decode_token = AsyncMock(side_effect=RuntimeError("boom"))
        monkeypatch.setattr(
            "xcore.kernel.middlewares.auth_resolver.get_auth_backend",
            lambda: backend,
        )
        mw = AuthResolverMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        result = await mw("plugin", "action", {}, next_call, MagicMock(), token="bad")

        assert result == {"status": "ok"}
        assert next_call.call_args.kwargs["principal"] is None


class TestActionPermissionMiddleware:
    @pytest.mark.asyncio
    async def test_no_permissions_declared_passes_through(self):
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = []
        handler.get_action_permission_groups.return_value = []
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        result = await mw("plugin", "ping", {}, next_call, handler, principal=None)

        assert result == {"status": "ok"}
        next_call.assert_called_once()

    @pytest.mark.asyncio
    async def test_denied_when_no_principal(self):
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = ["admin"]
        handler.get_action_permission_groups.return_value = []
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock()
        result = await mw(
            "plugin", "delete_user", {}, next_call, handler, principal=None
        )

        assert result["status"] == "error"
        assert result["code"] == "action_permission_denied"
        next_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_denied_when_role_missing(self):
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = ["admin"]
        handler.get_action_permission_groups.return_value = []
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock()
        principal = {"sub": "u1", "roles": ["viewer"]}
        result = await mw(
            "plugin", "delete_user", {}, next_call, handler, principal=principal
        )

        assert result["status"] == "error"
        assert result["code"] == "action_permission_denied"
        next_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_allowed_when_role_present(self):
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = ["admin"]
        handler.get_action_permission_groups.return_value = []
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        principal = {"sub": "u1", "roles": ["admin"]}
        result = await mw(
            "plugin", "delete_user", {}, next_call, handler, principal=principal
        )

        assert result == {"status": "ok"}
        next_call.assert_called_once()

    @pytest.mark.asyncio
    async def test_allowed_when_permission_present_instead_of_role(self):
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = ["write:users"]
        handler.get_action_permission_groups.return_value = []
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        principal = {"sub": "u1", "permissions": ["write:users"]}
        result = await mw(
            "plugin", "create_user", {}, next_call, handler, principal=principal
        )

        assert result == {"status": "ok"}

    @pytest.mark.asyncio
    async def test_handler_without_get_action_permissions_passes_through(self):
        """Virtual plugins (ex: KernelHandler) don't expose get_action_permissions."""
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = object()
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        result = await mw(
            "xcore", "plugin.list", {}, next_call, handler, principal=None
        )

        assert result == {"status": "ok"}

    @pytest.mark.asyncio
    async def test_group_satisfied_by_first_group(self):
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = []
        handler.get_action_permission_groups.return_value = [
            ["tenants:write"],
            ["admin:*"],
        ]
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        principal = {"sub": "owner", "permissions": ["tenants:write"]}
        result = await mw(
            "chat", "team_report", {}, next_call, handler, principal=principal
        )

        assert result == {"status": "ok"}
        next_call.assert_called_once()

    @pytest.mark.asyncio
    async def test_group_satisfied_by_second_group(self):
        """L'autre moitié de l'alternative : admin plateforme sans être owner du tenant."""
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = []
        handler.get_action_permission_groups.return_value = [
            ["tenants:write"],
            ["admin:*"],
        ]
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        principal = {"sub": "platform_admin", "permissions": ["admin:*"]}
        result = await mw(
            "chat", "team_report", {}, next_call, handler, principal=principal
        )

        assert result == {"status": "ok"}

    @pytest.mark.asyncio
    async def test_denied_when_no_group_fully_satisfied(self):
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = []
        handler.get_action_permission_groups.return_value = [
            ["tenants:write"],
            ["admin:*"],
        ]
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock()
        principal = {"sub": "member", "permissions": ["conversations:read"]}
        result = await mw(
            "chat", "team_report", {}, next_call, handler, principal=principal
        )

        assert result["status"] == "error"
        assert result["code"] == "action_permission_denied"
        next_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_group_requires_every_permission_within_it(self):
        """Un groupe à plusieurs permissions est un ET interne : en manquer une le disqualifie."""
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = []
        handler.get_action_permission_groups.return_value = [["a", "b"]]
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock()
        principal = {"sub": "u1", "permissions": ["a"]}
        result = await mw(
            "plugin", "action", {}, next_call, handler, principal=principal
        )

        assert result["status"] == "error"
        assert result["code"] == "action_permission_denied"

    @pytest.mark.asyncio
    async def test_denied_when_groups_declared_but_no_principal(self):
        """Fail-closed : mêmes règles que `permissions` seul."""
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = []
        handler.get_action_permission_groups.return_value = [["admin:*"]]
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock()
        result = await mw("chat", "team_report", {}, next_call, handler, principal=None)

        assert result["status"] == "error"
        assert result["code"] == "action_permission_denied"

    @pytest.mark.asyncio
    async def test_permissions_and_groups_both_declared_both_must_pass(self):
        """`permissions` (ET) et `permission_groups` (OU de ET) cumulés : les deux conditions s'appliquent."""
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock()
        handler.get_action_permissions.return_value = ["base:access"]
        handler.get_action_permission_groups.return_value = [
            ["tenants:write"],
            ["admin:*"],
        ]
        mw = ActionPermissionMiddleware()

        # Le ET (`permissions`) passe mais aucun groupe n'est couvert → refusé.
        next_call = AsyncMock()
        principal = {"sub": "u1", "permissions": ["base:access"]}
        result = await mw(
            "plugin", "action", {}, next_call, handler, principal=principal
        )
        assert result["status"] == "error"
        next_call.assert_not_called()

        # Un groupe est couvert mais le ET échoue → refusé.
        next_call = AsyncMock()
        principal = {"sub": "u2", "permissions": ["tenants:write"]}
        result = await mw(
            "plugin", "action", {}, next_call, handler, principal=principal
        )
        assert result["status"] == "error"
        next_call.assert_not_called()

        # Les deux conditions tiennent → autorisé.
        next_call = AsyncMock(return_value={"status": "ok"})
        principal = {"sub": "u3", "permissions": ["base:access", "tenants:write"]}
        result = await mw(
            "plugin", "action", {}, next_call, handler, principal=principal
        )
        assert result == {"status": "ok"}
        next_call.assert_called_once()

    @pytest.mark.asyncio
    async def test_handler_without_get_action_permission_groups_passes_through(self):
        """Rétrocompatible avec un handler qui n'expose pas get_action_permission_groups
        (ex: un LifecycleManager d'une version xcore antérieure à cette fonctionnalité).
        """
        from xcore.kernel.middlewares.action_permissions import (
            ActionPermissionMiddleware,
        )

        handler = MagicMock(spec=["get_action_permissions"])
        handler.get_action_permissions.return_value = []
        mw = ActionPermissionMiddleware()
        next_call = AsyncMock(return_value={"status": "ok"})
        result = await mw("plugin", "action", {}, next_call, handler, principal=None)

        assert result == {"status": "ok"}


class TestMiddlewareRegistry:
    def test_register_and_create_pipeline(self):
        from xcore.kernel.middlewares.middleware_registry import MiddlewareRegistry

        reg = MiddlewareRegistry()
        factory_called = []

        def my_factory(ctx):
            factory_called.append(ctx)
            mw = MagicMock()
            mw.__class__.__name__ = "MyMiddleware"
            return mw

        reg.register("my_mw", my_factory)
        pipeline = reg.create_pipeline(["my_mw"], {"key": "val"}, lambda: None)
        assert pipeline is not None
        assert len(factory_called) == 1

    def test_pipeline_missing_factory_logs_warning(self):
        from xcore.kernel.middlewares.middleware_registry import MiddlewareRegistry

        reg = MiddlewareRegistry()
        pipeline = reg.create_pipeline(["unknown_mw"], {}, lambda: None)
        assert pipeline is not None  # still returns pipeline, just empty

    def test_pipeline_factory_exception_logs_error(self):
        from xcore.kernel.middlewares.middleware_registry import MiddlewareRegistry

        reg = MiddlewareRegistry()

        def bad_factory(ctx):
            raise RuntimeError("boom")

        reg.register("bad", bad_factory)
        pipeline = reg.create_pipeline(["bad"], {}, lambda: None)
        assert pipeline is not None

    def test_register_overwrites(self):
        from xcore.kernel.middlewares.middleware_registry import MiddlewareRegistry

        reg = MiddlewareRegistry()
        calls = []
        reg.register("mw", lambda ctx: calls.append("first") or MagicMock())
        reg.register("mw", lambda ctx: calls.append("second") or MagicMock())
        reg.create_pipeline(["mw"], {}, lambda: None)
        assert "second" in calls


class TestRetryMiddlewareTransientOnly:
    """Seuls les codes transitoires sont retentés — un code métier peut
    cacher des effets de bord déjà produits (retry = doublon)."""

    def _mw(self, max_attempts=3):
        from xcore.kernel.middlewares.retry import RetryMiddleware

        manifest = MagicMock()
        manifest.runtime.retry.max_attempts = max_attempts
        manifest.runtime.retry.backoff_seconds = 0
        handler = MagicMock()
        handler.manifest = manifest
        return RetryMiddleware(), handler

    @pytest.mark.asyncio
    async def test_business_error_code_not_retried(self):
        mw, handler = self._mw()
        next_call = AsyncMock(
            return_value={"status": "error", "code": "exception", "msg": "boom"}
        )
        result = await mw("p", "a", {}, next_call, handler)
        assert next_call.await_count == 1
        assert result["code"] == "exception"

    @pytest.mark.asyncio
    async def test_timeout_code_is_retried(self):
        mw, handler = self._mw()
        ok = {"status": "ok", "result": "fine"}
        next_call = AsyncMock(
            side_effect=[
                {"status": "error", "code": "timeout", "msg": "slow"},
                ok,
            ]
        )
        result = await mw("p", "a", {}, next_call, handler)
        assert next_call.await_count == 2
        assert result["status"] == "ok"

    @pytest.mark.asyncio
    async def test_raised_exception_still_retried(self):
        mw, handler = self._mw()
        next_call = AsyncMock(side_effect=[RuntimeError("infra"), {"status": "ok"}])
        result = await mw("p", "a", {}, next_call, handler)
        assert next_call.await_count == 2
        assert result["status"] == "ok"
