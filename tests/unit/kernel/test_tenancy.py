"""
tests/unit/kernel/test_tenancy.py — Tests unitaires du système multi-tenant.

Couvre :
  - TenantAwareCache  : préfixage des clés, toutes les méthodes
  - TenantAwareDB     : search_path, context manager session()
  - TenantAwareScheduler : préfixage job_id, filtrage get_jobs()
  - wrap_services_for_tenant() : flags isolate_*, détection adapters DB
  - IPCAuthMiddleware : allow / deny / HTTP direct / enforce=False
  - TenantMiddleware  : header, sous-domaine, fallback, disabled
  - TenancyConfig     : parsing depuis dict
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ─────────────────────────────────────────────────────────────
# TenantAwareCache
# ─────────────────────────────────────────────────────────────


class TestTenantAwareCache:
    def _make(self, tenant="acme"):
        from xcore.kernel.tenancy.services import TenantAwareCache

        backend = MagicMock()
        backend.get = AsyncMock(return_value="val")
        backend.set = AsyncMock()
        backend.delete = AsyncMock()
        backend.exists = AsyncMock(return_value=True)
        backend.incr = AsyncMock(return_value=5)
        backend.keys = AsyncMock(return_value=["acme:a", "acme:b"])
        return TenantAwareCache(backend, tenant), backend

    @pytest.mark.asyncio
    async def test_get_prefixes_key(self):
        cache, backend = self._make()
        await cache.get("invoices")
        backend.get.assert_called_once_with("acme:invoices")

    @pytest.mark.asyncio
    async def test_set_prefixes_key(self):
        cache, backend = self._make()
        await cache.set("orders", [1, 2, 3], ttl=60)
        backend.set.assert_called_once_with("acme:orders", [1, 2, 3], ttl=60)

    @pytest.mark.asyncio
    async def test_delete_prefixes_key(self):
        cache, backend = self._make()
        await cache.delete("orders")
        backend.delete.assert_called_once_with("acme:orders")

    @pytest.mark.asyncio
    async def test_exists_prefixes_key(self):
        cache, backend = self._make()
        result = await cache.exists("orders")
        backend.exists.assert_called_once_with("acme:orders")
        assert result is True

    @pytest.mark.asyncio
    async def test_incr_prefixes_key(self):
        cache, backend = self._make()
        result = await cache.incr("counter", 3)
        backend.incr.assert_called_once_with("acme:counter", 3)
        assert result == 5

    @pytest.mark.asyncio
    async def test_keys_strips_prefix(self):
        cache, backend = self._make()
        keys = await cache.keys("*")
        backend.keys.assert_called_once_with("acme:*")
        assert keys == ["a", "b"]

    @pytest.mark.asyncio
    async def test_clear_deletes_matching_keys(self):
        cache, backend = self._make()
        backend.keys = AsyncMock(return_value=["acme:x", "acme:y"])
        backend.delete = AsyncMock()
        count = await cache.clear("*")
        assert count == 2
        assert backend.delete.call_count == 2

    def test_raw_backend_attributes_are_not_exposed(self):
        from xcore.kernel.tenancy.services import TenantAwareCache

        class FakeBackend:
            pipeline = "pipe"

        cache = TenantAwareCache(FakeBackend(), "acme")
        with pytest.raises(AttributeError):
            _ = cache.pipeline

    def test_different_tenants_have_different_prefixes(self):
        from xcore.kernel.tenancy.services import TenantAwareCache

        backend = MagicMock()
        cache_a = TenantAwareCache(backend, "acme")
        cache_b = TenantAwareCache(backend, "beta")
        assert cache_a._k("x") == "acme:x"
        assert cache_b._k("x") == "beta:x"

    def test_validate_tenant_rejects_non_string(self):
        from xcore.kernel.tenancy.services import _validate_tenant

        with pytest.raises(ValueError):
            _validate_tenant(123)  # type: ignore

    def test_validate_tenant_memoized(self):
        from xcore.kernel.tenancy.services import _validate_cached, _validate_tenant

        _validate_cached.cache_clear()
        _validate_tenant("memo-test")
        info = _validate_cached.cache_info()
        assert info.hits == 0
        _validate_tenant("memo-test")
        info2 = _validate_cached.cache_info()
        assert info2.hits >= 1

    def test_db_adapter_types_memoized(self):
        from xcore.kernel.tenancy.services import (
            _DB_ADAPTER_IMPORT_FAILED,
            _db_adapter_types,
        )

        # Cache current state if any
        types = _db_adapter_types()
        assert _db_adapter_types() is types  # same cached value
        # Import failed flag is set if no adapters base available in this env
        assert _DB_ADAPTER_IMPORT_FAILED in (True, False)


# ─────────────────────────────────────────────────────────────
# TenantAwareDB
# ─────────────────────────────────────────────────────────────


class TestTenantAwareDB:
    """SQLAlchemy/SQLite pour les opérations de façade; l'isolation PostgreSQL
    est vérifiée séparément dans test_tenancy_isolation_real.py."""

    @pytest.fixture
    async def tdb(self, tmp_path, monkeypatch):
        from xcore.configurations.sections import DatabaseConfig
        from xcore.kernel.tenancy.services import TenantAwareDB
        from xcore.services.database.adapters.async_sql import AsyncSQLAdapter

        adapter = AsyncSQLAdapter(
            "lite", DatabaseConfig(url=f"sqlite+aiosqlite:///{tmp_path}/t.db")
        )
        await adapter.connect()

        async def skip_postgres_hook(self, session):
            return None

        monkeypatch.setattr(TenantAwareDB, "_set_tenant_schema", skip_postgres_hook)
        yield TenantAwareDB(adapter, "acme")
        await adapter.disconnect()

    @pytest.mark.asyncio
    async def test_execute_accepts_raw_string(self, tdb):
        assert (await tdb.execute("SELECT 1")).scalar() == 1

    @pytest.mark.asyncio
    async def test_session_context_manager(self, tdb):
        from sqlalchemy import text

        async with tdb.session() as sess:
            with pytest.raises(AttributeError):
                _ = sess.connection
            with pytest.raises(AttributeError):
                _ = sess.get_bind
            assert (await sess.execute(text("SELECT 2"))).scalar() == 2

    @pytest.mark.asyncio
    async def test_fetch_one_and_all(self, tdb):
        assert await tdb.fetch_one("SELECT 1 AS id") == {"id": 1}
        assert await tdb.fetch_all("SELECT 1 AS id") == [{"id": 1}]

    def test_raw_db_handles_are_not_exposed(self):
        from xcore.kernel.tenancy.services import TenantAwareDB

        db = MagicMock()
        db.engine = "pg-engine"
        wrapper = TenantAwareDB(db, "acme")
        with pytest.raises(AttributeError):
            _ = wrapper.engine
        with pytest.raises(AttributeError):
            _ = wrapper.unknown_raw_method

    @pytest.mark.asyncio
    async def test_non_sql_adapter_fails_closed(self):
        from xcore.kernel.tenancy.services import TenantAwareDB

        sess = object()  # pas de get_bind : adapter non SQL (MongoDB)
        with pytest.raises(RuntimeError, match="dialecte"):
            await TenantAwareDB(MagicMock(), "acme")._set_tenant_schema(sess)

    @pytest.mark.asyncio
    async def test_unsupported_sql_dialect_fails_closed(self):
        from xcore.kernel.tenancy.services import TenantAwareDB

        sess = MagicMock()
        sess.get_bind.return_value.dialect.name = "sqlite"
        with pytest.raises(RuntimeError, match="PostgreSQL"):
            await TenantAwareDB(MagicMock(), "acme")._set_tenant_schema(sess)

    @pytest.mark.asyncio
    async def test_postgres_schema_is_checked_and_public_is_not_in_search_path(
        self, monkeypatch
    ):
        from sqlalchemy import event

        from xcore.kernel.tenancy.services import TenantAwareDB

        listeners = []
        monkeypatch.setattr(
            event, "listen", lambda target, name, fn: listeners.append(fn)
        )
        sess = MagicMock()
        sess.get_bind.return_value.dialect.name = "postgresql"
        sess.sync_session.in_transaction.return_value = False
        tdb = TenantAwareDB(MagicMock(), "acme")
        await tdb._set_tenant_schema(sess)

        def result(value):
            return SimpleNamespace(scalar=lambda: value)

        conn = MagicMock()
        conn.execute.side_effect = [result(True), result(None), result('"acme"')]
        listeners[0](None, None, conn)

        schema_check, schema_params = conn.execute.call_args_list[0].args
        set_path, path_params = conn.execute.call_args_list[1].args
        assert "pg_namespace" in str(schema_check)
        assert schema_params == {"schema": "acme"}
        assert "set_config" in str(set_path)
        assert path_params == {"sp": '"acme"'}
        assert "public" not in path_params["sp"]

    @pytest.mark.asyncio
    async def test_missing_postgres_schema_fails_closed(self, monkeypatch):
        from sqlalchemy import event

        from xcore.kernel.tenancy.services import TenantAwareDB

        listeners = []
        monkeypatch.setattr(
            event, "listen", lambda target, name, fn: listeners.append(fn)
        )
        sess = MagicMock()
        sess.get_bind.return_value.dialect.name = "postgresql"
        sess.sync_session.in_transaction.return_value = False
        await TenantAwareDB(MagicMock(), "acme")._set_tenant_schema(sess)

        conn = MagicMock()
        conn.execute.return_value.scalar.return_value = False
        with pytest.raises(RuntimeError, match="schéma tenant"):
            listeners[0](None, None, conn)
        conn.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_postgres_error_is_not_swallowed(self, monkeypatch):
        """Le SQL part dans le listener `after_begin` (pas à l'entrée de session)."""
        from sqlalchemy import event

        from xcore.kernel.tenancy.services import TenantAwareDB

        listeners = []
        monkeypatch.setattr(event, "listen", lambda t, n, fn: listeners.append(fn))
        sess = MagicMock()
        sess.get_bind.return_value.dialect.name = "postgresql"
        sess.sync_session.in_transaction.return_value = False
        sess.execute = AsyncMock()
        await TenantAwareDB(MagicMock(), "acme")._set_tenant_schema(sess)
        sess.execute.assert_not_called()  # aucun autobegin à l'entrée
        conn = MagicMock()
        conn.execute.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            listeners[0](None, None, conn)


# ─────────────────────────────────────────────────────────────
# TenantAwareScheduler
# ─────────────────────────────────────────────────────────────


class TestTenantAwareScheduler:
    def _make(self, tenant="acme"):
        from xcore.kernel.tenancy.services import TenantAwareScheduler

        backend = MagicMock()
        return TenantAwareScheduler(backend, tenant), backend

    def test_add_job_prefixes_id(self):
        sched, backend = self._make()
        sched.add_job(lambda: None, id="cleanup")
        backend.add_job.assert_called_once()
        assert backend.add_job.call_args.kwargs.get("job_id") == "acme:cleanup"

    def test_add_job_without_id_uses_prefixed_function_name(self):
        sched, backend = self._make()

        def fn():
            return None

        sched.add_job(fn)
        backend.add_job.assert_called_once()
        assert backend.add_job.call_args.kwargs["job_id"] == "acme:fn"

    def test_remove_job_prefixes_id(self):
        sched, backend = self._make()
        sched.remove_job("cleanup")
        backend.remove_job.assert_called_once_with("acme:cleanup")

    def test_get_job_prefixes_id(self):
        sched, backend = self._make()
        sched.get_job("cleanup")
        backend.get_job.assert_called_once_with("acme:cleanup")

    def test_pause_resume_job_prefix(self):
        sched, backend = self._make()
        sched.pause_job("myjob")
        sched.resume_job("myjob")
        backend.pause_job.assert_called_once_with("acme:myjob")
        backend.resume_job.assert_called_once_with("acme:myjob")

    def test_get_jobs_filters_by_tenant(self):
        sched, backend = self._make("acme")
        job_acme = MagicMock(id="acme:cleanup")
        job_beta = MagicMock(id="beta:cleanup")
        job_other = MagicMock(id="no_tenant")
        backend.get_jobs.return_value = [job_acme, job_beta, job_other]
        result = sched.get_jobs()
        assert result == [job_acme]

    def test_raw_scheduler_attributes_are_not_exposed(self):
        from xcore.kernel.tenancy.services import TenantAwareScheduler

        class FakeScheduler:
            timezone = "Europe/Paris"

        sched = TenantAwareScheduler(FakeScheduler(), "acme")
        with pytest.raises(AttributeError):
            _ = sched.timezone


# ─────────────────────────────────────────────────────────────
# wrap_services_for_tenant
# ─────────────────────────────────────────────────────────────


class TestWrapServicesForTenant:
    def _make_services(self):
        cache = MagicMock()
        db = MagicMock()
        scheduler = MagicMock()
        worker = MagicMock()
        return {"cache": cache, "db": db, "scheduler": scheduler, "worker": worker}

    def test_wraps_cache_when_isolate_cache(self):
        from xcore.kernel.tenancy.services import (
            TenantAwareCache,
            wrap_services_for_tenant,
        )

        svcs = self._make_services()
        result = wrap_services_for_tenant(
            svcs, "acme", isolate_cache=True, isolate_db=False
        )
        assert isinstance(result["cache"], TenantAwareCache)
        assert result["cache"]._tenant == "acme"

    def test_no_cache_wrap_when_disabled(self):
        from xcore.kernel.tenancy.services import (
            TenantAwareCache,
            wrap_services_for_tenant,
        )

        svcs = self._make_services()
        result = wrap_services_for_tenant(
            svcs, "acme", isolate_cache=False, isolate_db=False
        )
        assert not isinstance(result["cache"], TenantAwareCache)

    def test_wraps_db_when_isolate_db(self):
        from xcore.kernel.tenancy.services import (
            TenantAwareDB,
            wrap_services_for_tenant,
        )

        svcs = self._make_services()
        result = wrap_services_for_tenant(
            svcs, "acme", isolate_cache=False, isolate_db=True
        )
        assert isinstance(result["db"], TenantAwareDB)
        assert result["db"]._tenant == "acme"

    def test_no_db_wrap_when_disabled(self):
        from xcore.kernel.tenancy.services import (
            TenantAwareDB,
            wrap_services_for_tenant,
        )

        svcs = self._make_services()
        result = wrap_services_for_tenant(
            svcs, "acme", isolate_cache=False, isolate_db=False
        )
        assert not isinstance(result["db"], TenantAwareDB)

    def test_wraps_scheduler_when_enabled(self):
        from xcore.kernel.tenancy.services import (
            TenantAwareScheduler,
            wrap_services_for_tenant,
        )

        svcs = self._make_services()
        result = wrap_services_for_tenant(
            svcs, "acme", isolate_cache=False, isolate_db=False, isolate_scheduler=True
        )
        assert isinstance(result["scheduler"], TenantAwareScheduler)

    def test_no_scheduler_wrap_by_default(self):
        from xcore.kernel.tenancy.services import (
            TenantAwareScheduler,
            wrap_services_for_tenant,
        )

        svcs = self._make_services()
        result = wrap_services_for_tenant(
            svcs, "acme", isolate_cache=False, isolate_db=False
        )
        assert not isinstance(result["scheduler"], TenantAwareScheduler)

    def test_worker_never_wrapped(self):
        from xcore.kernel.tenancy.services import wrap_services_for_tenant

        svcs = self._make_services()
        original_worker = svcs["worker"]
        result = wrap_services_for_tenant(svcs, "acme")
        assert result["worker"] is original_worker

    def test_named_db_adapters_also_wrapped(self):
        from xcore.kernel.tenancy.services import (
            TenantAwareDB,
            wrap_services_for_tenant,
        )

        class FakeAsyncSQLAdapter:
            pass

        svcs = {
            "db": MagicMock(),
            "analytics": FakeAsyncSQLAdapter(),
            "cache": MagicMock(),
        }
        result = wrap_services_for_tenant(
            svcs, "acme", isolate_cache=False, isolate_db=True
        )
        assert isinstance(result["analytics"], TenantAwareDB)

    def test_original_dict_not_mutated(self):
        from xcore.kernel.tenancy.services import wrap_services_for_tenant

        svcs = self._make_services()
        original_cache = svcs["cache"]
        wrap_services_for_tenant(svcs, "acme")
        assert svcs["cache"] is original_cache  # pas de mutation in-place

    def test_none_cache_not_wrapped(self):
        from xcore.kernel.tenancy.services import (
            TenantAwareCache,
            wrap_services_for_tenant,
        )

        svcs = {"cache": None, "db": MagicMock()}
        result = wrap_services_for_tenant(
            svcs, "acme", isolate_cache=True, isolate_db=False
        )
        assert result["cache"] is None


# ─────────────────────────────────────────────────────────────
# IPCAuthMiddleware
# ─────────────────────────────────────────────────────────────


class TestIPCAuthMiddleware:
    def _make_loader(self, allowed_callers):
        manifest = MagicMock()
        manifest.allowed_callers = allowed_callers
        loader = MagicMock()
        loader.get_manifest.return_value = manifest
        return loader

    async def _call(self, mw, caller, plugin="target"):
        next_fn = AsyncMock(return_value={"status": "ok"})
        result = await mw(
            plugin, "action", {}, next_fn, handler=MagicMock(), caller=caller
        )
        return result, next_fn

    @pytest.mark.asyncio
    async def test_http_direct_call_passes_through(self):
        from xcore.kernel.runtime.middlewares.ipc_auth import IPCAuthMiddleware
        from xcore.kernel.tenancy.services import wrap_services_for_tenant

        loader = self._make_loader([])
        mw = IPCAuthMiddleware(loader, enforce=True)
        result, next_fn = await self._call(mw, caller=None)
        assert result == {"status": "ok"}
        next_fn.assert_called_once()

    @pytest.mark.asyncio
    async def test_enforce_false_allows_all_ipc(self):
        from xcore.kernel.runtime.middlewares.ipc_auth import IPCAuthMiddleware

        loader = self._make_loader([])  # liste vide = deny normalement
        mw = IPCAuthMiddleware(loader, enforce=False)
        result, next_fn = await self._call(mw, caller="billing")
        assert result == {"status": "ok"}
        next_fn.assert_called_once()

    @pytest.mark.asyncio
    async def test_empty_allowed_callers_denies(self):
        from xcore.kernel.runtime.middlewares.ipc_auth import IPCAuthMiddleware

        loader = self._make_loader([])
        mw = IPCAuthMiddleware(loader, enforce=True)
        result, next_fn = await self._call(mw, caller="billing")
        assert result["status"] == "error"
        assert result["code"] == "ipc_denied"
        next_fn.assert_not_called()

    @pytest.mark.asyncio
    async def test_caller_in_allowed_list_passes(self):
        from xcore.kernel.runtime.middlewares.ipc_auth import IPCAuthMiddleware

        loader = self._make_loader(["billing", "crm"])
        mw = IPCAuthMiddleware(loader, enforce=True)
        result, next_fn = await self._call(mw, caller="billing")
        assert result == {"status": "ok"}
        next_fn.assert_called_once()

    @pytest.mark.asyncio
    async def test_caller_not_in_allowed_list_denied(self):
        from xcore.kernel.runtime.middlewares.ipc_auth import IPCAuthMiddleware

        loader = self._make_loader(["crm"])
        mw = IPCAuthMiddleware(loader, enforce=True)
        result, next_fn = await self._call(mw, caller="billing")
        assert result["status"] == "error"
        assert result["code"] == "ipc_denied"
        next_fn.assert_not_called()

    @pytest.mark.asyncio
    async def test_manifest_not_found_denies(self):
        from xcore.kernel.runtime.middlewares.ipc_auth import IPCAuthMiddleware

        loader = MagicMock()
        loader.get_manifest.return_value = None
        mw = IPCAuthMiddleware(loader, enforce=True)
        result, next_fn = await self._call(mw, caller="billing")
        assert result["status"] == "error"
        assert result["code"] == "ipc_denied"

    @pytest.mark.asyncio
    async def test_deny_message_contains_plugin_names(self):
        from xcore.kernel.runtime.middlewares.ipc_auth import IPCAuthMiddleware

        loader = self._make_loader(["crm"])
        mw = IPCAuthMiddleware(loader, enforce=True)
        result, _ = await self._call(mw, caller="billing", plugin="inventory")
        assert "billing" in result["msg"]
        assert "inventory" in result["msg"]


# ─────────────────────────────────────────────────────────────
# TenantMiddleware
# ─────────────────────────────────────────────────────────────


class TestTenantMiddleware:
    def _make_config(self, **kwargs):
        from xcore.configurations.sections import TenancyConfig

        return TenancyConfig(**kwargs)

    def _make_scope(self, headers=None, host="app.example.com"):
        return {
            "type": "http",
            "headers": [
                (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
            ],
            "server": (host, 80),
        }

    async def _dispatch_with_principal(self, call_next, principal):
        from starlette.requests import Request
        from xcore.kernel.tenancy.middleware import TenantMiddleware

        config = self._make_config(enabled=True, default_tenant="default")
        scope = self._make_scope(headers={"X-Tenant-ID": "acme"})
        scope.update(method="GET", path="/", query_string=b"", root_path="")
        request = Request(scope)
        middleware = TenantMiddleware(MagicMock(), config=config)
        with patch(
            "xcore.kernel.tenancy.middleware.resolve_principal_from_request",
            new=AsyncMock(return_value=principal),
        ):
            return await middleware.dispatch(request, call_next)

    @pytest.mark.asyncio
    async def test_context_is_visible_during_request_and_reset_after_success(self):
        from starlette.responses import Response
        from xcore.kernel.api.auth import get_current_principal
        from xcore.kernel.tenancy.services import _current_tenant_id

        principal = {"sub": "user-1", "tenant": "acme"}

        async def call_next(request):
            assert _current_tenant_id.get() == "acme"
            assert get_current_principal() == principal
            return Response()

        await self._dispatch_with_principal(call_next, principal)

        assert _current_tenant_id.get() == "default"
        assert get_current_principal() is None

    @pytest.mark.asyncio
    async def test_context_is_reset_after_request_error(self):
        from xcore.kernel.api.auth import get_current_principal
        from xcore.kernel.tenancy.services import _current_tenant_id

        principal = {"sub": "user-1", "tenant": "acme"}

        async def call_next(request):
            assert _current_tenant_id.get() == "acme"
            assert get_current_principal() == principal
            raise RuntimeError("route failed")

        with pytest.raises(RuntimeError, match="route failed"):
            await self._dispatch_with_principal(call_next, principal)

        assert _current_tenant_id.get() == "default"
        assert get_current_principal() is None

    @pytest.mark.asyncio
    async def test_header_extraction(self):
        from xcore.kernel.tenancy.middleware import TenantMiddleware

        config = self._make_config(
            enabled=True, header="X-Tenant-ID", default_tenant="default"
        )
        injected = {}

        async def call_next(request):
            injected["tenant"] = request.state.tenant_id
            from starlette.responses import Response

            return Response()

        from starlette.requests import Request

        scope = self._make_scope(headers={"X-Tenant-ID": "acme"})
        scope["method"] = "GET"
        scope["path"] = "/"
        scope["query_string"] = b""
        scope["root_path"] = ""

        mw = TenantMiddleware(MagicMock(), config=config)
        request = Request(scope)
        with patch(
            "xcore.kernel.tenancy.middleware.resolve_principal_from_request",
            new=AsyncMock(return_value={"sub": "user-1", "tenant": "acme"}),
        ):
            await mw.dispatch(request, call_next)
        assert injected["tenant"] == "acme"

    @pytest.mark.asyncio
    async def test_claim_used_without_request_tenant(self):
        from xcore.kernel.tenancy.middleware import TenantMiddleware

        config = self._make_config(
            enabled=True, header="X-Tenant-ID", default_tenant="default"
        )
        injected = {}

        async def call_next(request):
            injected["tenant"] = request.state.tenant_id
            from starlette.responses import Response

            return Response()

        from starlette.requests import Request

        scope = self._make_scope(headers={})  # no tenant header
        scope["method"] = "GET"
        scope["path"] = "/"
        scope["query_string"] = b""
        scope["root_path"] = ""

        mw = TenantMiddleware(MagicMock(), config=config)
        request = Request(scope)
        with patch(
            "xcore.kernel.tenancy.middleware.resolve_principal_from_request",
            new=AsyncMock(return_value={"sub": "user-1", "tenant": "acme"}),
        ):
            await mw.dispatch(request, call_next)
        assert injected["tenant"] == "acme"

    @pytest.mark.asyncio
    async def test_disabled_injects_default_tenant(self):
        from xcore.kernel.tenancy.middleware import TenantMiddleware

        config = self._make_config(enabled=False, default_tenant="default")
        injected = {}

        async def call_next(request):
            injected["tenant"] = request.state.tenant_id
            from starlette.responses import Response

            return Response()

        from starlette.requests import Request

        scope = self._make_scope(headers={"X-Tenant-ID": "acme"})
        scope["method"] = "GET"
        scope["path"] = "/"
        scope["query_string"] = b""
        scope["root_path"] = ""

        mw = TenantMiddleware(MagicMock(), config=config)
        request = Request(scope)
        await mw.dispatch(request, call_next)
        # disabled → ignore header, inject default
        assert injected["tenant"] == "default"

    @pytest.mark.asyncio
    async def test_subdomain_extraction(self):
        from xcore.kernel.tenancy.middleware import TenantMiddleware

        config = self._make_config(
            enabled=True,
            header="X-Tenant-ID",
            subdomain=True,
            default_tenant="default",
        )
        injected = {}

        async def call_next(request):
            injected["tenant"] = request.state.tenant_id
            from starlette.responses import Response

            return Response()

        from starlette.requests import Request

        scope = self._make_scope(
            headers={"host": "beta.example.com"}, host="beta.example.com"
        )
        scope["method"] = "GET"
        scope["path"] = "/"
        scope["query_string"] = b""
        scope["root_path"] = ""

        mw = TenantMiddleware(MagicMock(), config=config)
        request = Request(scope)
        with patch(
            "xcore.kernel.tenancy.middleware.resolve_principal_from_request",
            new=AsyncMock(return_value={"sub": "user-1", "tenant": "beta"}),
        ):
            await mw.dispatch(request, call_next)
        assert injected["tenant"] == "beta"


# ─────────────────────────────────────────────────────────────
# TenancyConfig parsing
# ─────────────────────────────────────────────────────────────


class TestTenancyConfigParsing:
    def test_defaults(self):
        from xcore.configurations.sections import TenancyConfig

        cfg = TenancyConfig()
        assert cfg.enabled is False
        assert cfg.header == "X-Tenant-ID"
        assert cfg.subdomain is False
        assert cfg.default_tenant == "default"
        assert cfg.isolate_cache is True
        assert cfg.isolate_db is True
        assert cfg.isolate_scheduler is False
        assert cfg.enforce_ipc is True

    def test_parse_from_loader(self):
        from xcore.configurations.loader import ConfigLoader

        raw = {
            "tenancy": {
                "enabled": True,
                "header": "X-App-Tenant",
                "subdomain": True,
                "default_tenant": "global",
                "isolate_cache": False,
                "isolate_db": True,
                "isolate_scheduler": True,
                "enforce_ipc": False,
            }
        }
        cfg = ConfigLoader._parse_tenancy(raw["tenancy"])
        assert cfg.enabled is True
        assert cfg.header == "X-App-Tenant"
        assert cfg.subdomain is True
        assert cfg.default_tenant == "global"
        assert cfg.isolate_cache is False
        assert cfg.isolate_scheduler is True
        assert cfg.enforce_ipc is False

    def test_partial_config_uses_defaults(self):
        from xcore.configurations.loader import ConfigLoader

        cfg = ConfigLoader._parse_tenancy({"enabled": True})
        assert cfg.enabled is True
        assert cfg.header == "X-Tenant-ID"
        assert cfg.isolate_cache is True


async def test_tenant_cache_get_or_set_isole_les_tenants():
    from xcore.kernel.tenancy.services import TenantAwareCache
    from xcore.services.cache.backends.memory import MemoryBackend
    from xcore.services.cache.service import CacheService

    raw = CacheService.__new__(CacheService)
    raw._backend = MemoryBackend()
    a = TenantAwareCache(raw, tenant_id="a")
    b = TenantAwareCache(raw, tenant_id="b")

    async def va():
        return "valeur-a"

    async def vb():
        return "valeur-b"

    assert await a.get_or_set("k", va) == "valeur-a"
    assert await b.get_or_set("k", vb) == "valeur-b"
    assert await a.get("k") == "valeur-a"
    assert await b.get("k") == "valeur-b"


# ─────────────────────────────────────────────────────────────
# tenancy.public_paths : les routes qui ne PEUVENT pas exiger d'identité
#
# Pourquoi ce bloc existe : avec `enabled: true`, le middleware exigeait un principal sur CHAQUE route, sans
# exclusion possible. Une application ne pouvait donc pas servir sa page de connexion (on n'a pas encore de jeton),
# les fichiers de son interface, ni une URL signée — toutes répondaient 401 avant d'atteindre la route. Mesuré sur un
# hôte réel : `/auth/login` et les fichiers statiques du Desk, tous inaccessibles.
# ─────────────────────────────────────────────────────────────


class TestPathIsPublic:
    def _match(self, path, patterns):
        from xcore.kernel.tenancy.middleware import path_is_public

        return path_is_public(path, patterns)

    def test_exact_path(self):
        assert self._match("/auth/login", ("/auth/login",))
        assert not self._match("/auth/logout", ("/auth/login",))

    def test_prefix_covers_the_prefix_itself_and_below(self):
        assert self._match("/desk", ("/desk/*",))
        assert self._match("/desk/", ("/desk/*",))
        assert self._match("/desk/assets/app.js", ("/desk/*",))

    def test_a_prefix_does_not_leak_to_a_sibling(self):
        """`/desk/*` ne doit pas ouvrir `/desktop` : le préfixe garde sa barre."""
        assert not self._match("/desktop", ("/desk/*",))
        assert not self._match("/desktop/secret", ("/desk/*",))

    def test_no_patterns_means_nothing_is_public(self):
        assert not self._match("/auth/login", ())

    def test_a_climbing_request_path_is_never_public(self):
        """Le serveur ASGI rend le chemin DÉCODÉ : « /desk/..%2f..%2fadmin » arrive en « /desk/../../admin ».

        Il commence par « /desk/ » et serait donc reconnu public, alors que le routage l'enverrait ailleurs. C'est la
        requête qu'on refuse ici, pas le motif (celui-ci est validé au chargement).
        """
        assert not self._match("/desk/../../admin", ("/desk/*",))
        assert not self._match("/desk/..", ("/desk/*",))
        # Un segment qui CONTIENT deux points sans être « .. » reste légitime.
        assert self._match("/desk/a..b", ("/desk/*",))


class TestPublicPathProblem:
    def _problem(self, pattern):
        from xcore.configurations.sections import public_path_problem

        return public_path_problem(pattern)

    def test_a_good_pattern_has_no_problem(self):
        assert self._problem("/auth/login") is None
        assert self._problem("/desk/*") is None

    def test_a_relative_pattern_is_refused(self):
        assert "absolu" in (self._problem("auth/login") or "")

    def test_a_climbing_pattern_is_refused(self):
        assert ".." in (self._problem("/desk/../admin") or "")

    def test_a_star_in_the_middle_is_refused(self):
        """Une étoile au milieu demanderait un moteur de glob dont la portée se rediscute à chaque lecture."""
        assert "étoile" in (self._problem("/a/*/b") or "")
        assert "étoile" in (self._problem("/pre*") or "")

    def test_an_empty_or_non_string_pattern_is_refused(self):
        assert self._problem("") is not None
        assert self._problem(None) is not None
        assert self._problem(12) is not None


class TestPublicPathsInTheMiddleware:
    def _make_config(self, **kwargs):
        from xcore.configurations.sections import TenancyConfig

        return TenancyConfig(**kwargs)

    async def _dispatch(self, path, principal, **cfg):
        from starlette.requests import Request
        from starlette.responses import Response
        from xcore.kernel.tenancy.middleware import TenantMiddleware

        scope = {
            "type": "http",
            "headers": [],
            "server": ("app.example.com", 80),
            "method": "GET",
            "path": path,
            "query_string": b"",
            "root_path": "",
        }
        request = Request(scope)
        seen = {}

        async def call_next(req):
            seen["tenant_id"] = getattr(req.state, "tenant_id", "ABSENT")
            seen["authenticated"] = getattr(req.state, "tenant_authenticated", "ABSENT")
            return Response("ok")

        middleware = TenantMiddleware(
            MagicMock(), config=self._make_config(enabled=True, **cfg)
        )
        with patch(
            "xcore.kernel.tenancy.middleware.resolve_principal_from_request",
            new=AsyncMock(return_value=principal),
        ):
            response = await middleware.dispatch(request, call_next)
        return response, seen

    @pytest.mark.asyncio
    async def test_a_protected_path_still_demands_a_principal(self):
        """La règle d'origine ne bouge pas : hors des chemins déclarés, pas d'identité, pas de requête."""
        response, seen = await self._dispatch("/invoices", None, public_paths=("/auth/login",))
        assert response.status_code == 401
        assert seen == {}  # la route n'a jamais été atteinte

    @pytest.mark.asyncio
    async def test_a_public_path_passes_without_any_identity(self):
        response, seen = await self._dispatch("/auth/login", None, public_paths=("/auth/login",))
        assert response.status_code == 200
        # Pas de repli sur `default_tenant` : ce serait servir les données d'une organisation à un appel anonyme.
        assert seen["tenant_id"] is None
        assert seen["authenticated"] is False

    @pytest.mark.asyncio
    async def test_a_public_path_with_a_valid_token_is_bound_as_usual(self):
        """Public ne veut pas dire anonyme : si l'appel porte un jeton utilisable, le tenant est lié normalement."""
        response, seen = await self._dispatch(
            "/desk/config.json", {"tenant": "acme"}, public_paths=("/desk/*",)
        )
        assert response.status_code == 200
        assert seen["tenant_id"] == "acme"
        assert seen["authenticated"] is True

    @pytest.mark.asyncio
    async def test_a_public_path_survives_an_unreadable_token(self):
        """Un jeton illisible sur une route publique n'est pas une faute : la route n'en demandait pas."""
        from starlette.requests import Request
        from starlette.responses import Response
        from xcore.kernel.tenancy.middleware import TenantMiddleware

        scope = {
            "type": "http", "headers": [], "server": ("app.example.com", 80),
            "method": "GET", "path": "/auth/login", "query_string": b"", "root_path": "",
        }
        request = Request(scope)

        async def call_next(req):
            return Response("ok")

        middleware = TenantMiddleware(
            MagicMock(), config=self._make_config(enabled=True, public_paths=("/auth/login",))
        )
        with patch(
            "xcore.kernel.tenancy.middleware.resolve_principal_from_request",
            new=AsyncMock(side_effect=RuntimeError("jeton illisible")),
        ):
            assert (await middleware.dispatch(request, call_next)).status_code == 200

    @pytest.mark.asyncio
    async def test_a_climbing_path_does_not_borrow_a_public_prefix(self):
        """Le garde-fou du chemin remontant, vu depuis le middleware : la requête est refusée, pas servie."""
        response, _ = await self._dispatch(
            "/desk/../../invoices", None, public_paths=("/desk/*",)
        )
        assert response.status_code == 401


class TestTenantClaimName:
    """`tenancy.tenant_claim` : un fournisseur d'identité qui écrit `tenant_id` était refusé à chaque requête."""

    def _tenant(self, payload, claim=None):
        from xcore.kernel.api.auth import principal_tenant

        return principal_tenant(payload, claim)

    def test_the_default_is_unchanged(self):
        assert self._tenant({"tenant": "acme"}) == "acme"
        assert self._tenant({"user": {"tenant": "acme"}}) == "acme"
        assert self._tenant({"tenant_id": "acme"}) is None

    def test_a_named_claim_is_read_at_the_root_and_under_user(self):
        assert self._tenant({"tenant_id": "acme"}, "tenant_id") == "acme"
        assert self._tenant({"user": {"tenant_id": "acme"}}, "tenant_id") == "acme"

    def test_a_named_claim_does_not_fall_back_to_tenant(self):
        """Nommer un claim, c'est dire LEQUEL : en lire un autre en secours cacherait une erreur de configuration."""
        assert self._tenant({"tenant": "acme"}, "tenant_id") is None

    def test_nothing_usable_is_none(self):
        assert self._tenant(None, "tenant_id") is None
        assert self._tenant({}, "tenant_id") is None
        assert self._tenant({"tenant_id": ""}, "tenant_id") is None
