"""Tests for MarketplaceClient."""

import json
import time
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from xcore.marketplace.client import MarketplaceClient, MarketplaceError


def _make_client(tmp_path, **overrides):
    config = MagicMock()
    config.raw = {
        "marketplace": {
            "url": "https://marketplace.example.com",
            "api_key": "test-key",
            "timeout": 5,
            "cache_ttl": 60,
            **overrides,
        }
    }
    with patch("xcore.marketplace.client.CACHE_DIR", tmp_path):
        with patch.object(Path, "mkdir"):
            with patch.object(Path, "chmod"):
                client = MarketplaceClient.__new__(MarketplaceClient)
                client._base_url = "https://marketplace.example.com"
                client._api_key = overrides.get("api_key", "test-key")
                client._timeout = overrides.get("timeout", 5)
                client._cache_ttl = overrides.get("cache_ttl", 60)
                client._cache_dir = tmp_path
    return client


def _make_simple_client(tmp_path, api_key="test-key"):
    class _Cfg:
        raw = {
            "marketplace": {
                "url": "https://mp.example.com",
                "api_key": api_key,
                "timeout": 5,
                "cache_ttl": 60,
            }
        }

    with patch.object(Path, "mkdir"):
        with patch.object(Path, "chmod"):
            return MarketplaceClient(_Cfg())


class TestMarketplaceClientInit:
    def test_init_reads_config(self, tmp_path):
        client = _make_simple_client(tmp_path)
        assert urlparse(client._base_url).hostname == "mp.example.com"

    def test_init_default_url(self, tmp_path):
        class _Cfg:
            raw = {"marketplace": {}}

        with patch.object(Path, "mkdir"):
            with patch.object(Path, "chmod"):
                client = MarketplaceClient(_Cfg())
        assert "xcorehub.dev" in client._base_url

    def test_init_rejects_plain_http(self, tmp_path):
        """http:// exposerait la clé API en clair — refusé hors loopback."""

        class _Cfg:
            raw = {"marketplace": {"url": "http://marketplace.example.com"}}

        with patch.object(Path, "mkdir"):
            with patch.object(Path, "chmod"):
                with pytest.raises(MarketplaceError, match="https"):
                    MarketplaceClient(_Cfg())

    def test_init_allows_http_on_loopback(self, tmp_path):
        class _Cfg:
            raw = {"marketplace": {"url": "http://localhost:8080"}}

        with patch.object(Path, "mkdir"):
            with patch.object(Path, "chmod"):
                client = MarketplaceClient(_Cfg())
        assert client._base_url == "http://localhost:8080"


class TestHashKey:
    def test_http_get_invalid_scheme(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with pytest.raises(MarketplaceError, match="protocol"):
            client._http_get("ftp://bad.url/plugins")

    def test_http_post_invalid_scheme(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with pytest.raises(MarketplaceError, match="protocol"):
            client._http_post("ftp://bad.url/plugins/x/rate", {"score": 5})

    def test_http_get_http_error(self, tmp_path):
        client = _make_simple_client(tmp_path)
        err = HTTPError("http://x.com", 404, "Not Found", {}, None)
        with patch("xcore.marketplace.client.urlopen", side_effect=err):
            with pytest.raises(MarketplaceError, match="HTTP 404"):
                client._http_get("https://mp.example.com/plugins")

    def test_http_get_url_error(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch(
            "xcore.marketplace.client.urlopen",
            side_effect=URLError("connection refused"),
        ):
            with pytest.raises(MarketplaceError, match="Connection"):
                client._http_get("https://mp.example.com/plugins")

    def test_http_get_generic_error(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch(
            "xcore.marketplace.client.urlopen", side_effect=RuntimeError("boom")
        ):
            with pytest.raises(MarketplaceError, match="Network"):
                client._http_get("https://mp.example.com/plugins")

    def test_http_post_http_error(self, tmp_path):
        client = _make_simple_client(tmp_path)
        err = HTTPError("https://mp.example.com", 403, "Forbidden", {}, None)
        with patch("xcore.marketplace.client.urlopen", side_effect=err):
            with pytest.raises(MarketplaceError, match="HTTP 403"):
                client._http_post("https://mp.example.com/plugins/x/rate", {"score": 5})

    def test_http_post_url_error(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch("xcore.marketplace.client.urlopen", side_effect=URLError("timeout")):
            with pytest.raises(MarketplaceError, match="Connection"):
                client._http_post("https://mp.example.com/p/rate", {"score": 5})

    def test_http_get_success(self, tmp_path):
        client = _make_simple_client(tmp_path)
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read.return_value = json.dumps([{"name": "auth"}]).encode()
        with patch("xcore.marketplace.client.urlopen", return_value=mock_resp):
            result = client._http_get("https://mp.example.com/plugins")
        assert isinstance(result, list)

    def test_http_post_success(self, tmp_path):
        client = _make_simple_client(tmp_path)
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read.return_value = json.dumps({"status": "ok"}).encode()
        with patch("xcore.marketplace.client.urlopen", return_value=mock_resp):
            result = client._http_post(
                "https://mp.example.com/plugins/x/rate", {"score": 5}
            )
        assert result["status"] == "ok"


class TestHeaders:
    def test_headers_with_api_key(self, tmp_path):
        client = _make_simple_client(tmp_path, api_key="my-key")
        headers = client._headers()
        assert headers["X-API-Key"] == "my-key"
        assert "Authorization" not in headers

    def test_headers_without_api_key(self, tmp_path):
        client = _make_simple_client(tmp_path, api_key="")
        headers = client._headers()
        assert "Authorization" not in headers
        assert headers["Accept"] == "application/json"


class TestCache:
    def test_cache_path(self, tmp_path):
        client = _make_simple_client(tmp_path)
        path = client._cache_path("my_key")
        assert path.name == "my_key.json"

    def test_cache_path_sanitizes_key(self, tmp_path):
        client = _make_simple_client(tmp_path)
        path = client._cache_path("search/auth plugin")
        assert "/" not in path.name
        assert " " not in path.name

    def test_read_cache_missing_file(self, tmp_path):
        client = _make_simple_client(tmp_path)
        result = client._read_cache("nonexistent_key")
        assert result is None

    def test_write_and_read_cache(self, tmp_path):
        client = _make_simple_client(tmp_path)
        client._cache_dir = tmp_path

        def real_cache_path(key):
            safe_key = "".join(c if c.isalnum() or c in "-_" else "_" for c in key)
            return tmp_path / f"{safe_key}.json"

        client._cache_path = real_cache_path
        client._write_cache("list", [{"name": "auth"}])
        result = client._read_cache("list")
        assert result == [{"name": "auth"}]

    def test_read_cache_expired(self, tmp_path):
        client = _make_simple_client(tmp_path)
        client._cache_ttl = 1

        def real_cache_path(key):
            safe_key = "".join(c if c.isalnum() or c in "-_" else "_" for c in key)
            return tmp_path / f"{safe_key}.json"

        client._cache_path = real_cache_path
        path = real_cache_path("old_key")
        path.write_text(json.dumps({"_ts": time.time() - 100, "data": "old"}))
        result = client._read_cache("old_key")
        assert result is None

    def test_read_cache_corrupted(self, tmp_path):
        client = _make_simple_client(tmp_path)

        def real_cache_path(key):
            return tmp_path / f"{key}.json"

        client._cache_path = real_cache_path
        real_cache_path("bad").write_text("NOT JSON {{")
        result = client._read_cache("bad")
        assert result is None

    def test_invalidate_specific_key(self, tmp_path):
        client = _make_simple_client(tmp_path)

        def real_cache_path(key):
            return tmp_path / f"{key}.json"

        client._cache_path = real_cache_path
        f = real_cache_path("list")
        f.write_text(json.dumps({"_ts": time.time(), "data": []}))
        client.invalidate_cache("list")
        assert not f.exists()

    def test_invalidate_all(self, tmp_path):
        client = _make_simple_client(tmp_path)

        def real_cache_path(key):
            return tmp_path / f"{key}.json"

        client._cache_path = real_cache_path
        (tmp_path / "a.json").write_text("{}")
        (tmp_path / "b.json").write_text("{}")
        import xcore.marketplace.client as mkt_module

        original_cache_dir = mkt_module.CACHE_DIR
        mkt_module.CACHE_DIR = tmp_path
        try:
            client.invalidate_cache()
        finally:
            mkt_module.CACHE_DIR = original_cache_dir
        assert list(tmp_path.glob("*.json")) == []


class TestPublicAPI:
    @pytest.mark.asyncio
    async def test_rate_plugin_invalid_score(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with pytest.raises(ValueError, match="Score"):
            await client.rate_plugin("auth", score=6)

    @pytest.mark.asyncio
    async def test_rate_plugin_requires_user_session(self, tmp_path):
        # La notation exige un JWT utilisateur : impossible avec une clé API.
        client = _make_simple_client(tmp_path)
        with patch.object(client, "_post") as mock_post:
            with pytest.raises(MarketplaceError, match="session utilisateur"):
                await client.rate_plugin("auth", score=5)
            mock_post.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_plugin_returns_none_on_error(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(client, "_get", side_effect=MarketplaceError("not found", status=404)):
            result = await client.get_plugin("unknown")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_plugin_propagates_other_errors(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(client, "_get", side_effect=MarketplaceError("boom", status=500)):
            with pytest.raises(MarketplaceError):
                await client.get_plugin("auth")

    @pytest.mark.asyncio
    async def test_list_plugins(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(client, "_get", return_value=[{"name": "auth"}]) as mock_get:
            result = await client.list_plugins()
        assert result == [{"name": "auth"}]

    @pytest.mark.asyncio
    async def test_trending(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(
            client, "_get", return_value=[{"name": "popular"}]
        ) as mock_get:
            result = await client.trending(limit=5)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_search(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(client, "_get", return_value=[]) as mock_get:
            result = await client.search("auth")
        assert result == []

    @pytest.mark.asyncio
    async def test_get_versions(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(
            client, "_get", return_value={"slug": "auth", "versions": [{"version": "1.0"}]}
        ) as mock_get:
            result = await client.get_versions("auth")
        assert result[0]["version"] == "1.0"
        assert mock_get.call_args.args[0] == "/app/marketplace/plugins/auth"


class TestRealContract:
    """Chemins et formes du vrai marketplace (xcore-team/marketplace)."""

    @pytest.mark.asyncio
    async def test_list_plugins_paths_and_items(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(client, "_get", return_value={"items": [{"slug": "a"}], "total": 1}) as g:
            result = await client.list_plugins(page=2, per_page=10, search="auth")
        assert result == [{"slug": "a"}]
        path = g.call_args.args[0]
        assert path.startswith("/app/marketplace/plugins?")
        assert "offset=10" in path and "limit=10" in path and "search=auth" in path

    @pytest.mark.asyncio
    async def test_services_catalog_returns_plain_list(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(client, "_get", return_value=[{"slug": "cache"}]) as g:
            result = await client.trending(limit=3, kind="service")
        assert result == [{"slug": "cache"}]
        assert g.call_args.args[0].startswith("/app/xservices/services?")
        assert "sort=installs" in g.call_args.args[0]

    @pytest.mark.asyncio
    async def test_unknown_catalog(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with pytest.raises(ValueError, match="Catalogue inconnu"):
            await client.list_plugins(kind="widget")

    @pytest.mark.asyncio
    async def test_check_update_is_never_cached(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(client, "_get", return_value={"update_available": True}) as g:
            result = await client.check_update("auth", current="1.0.0")
        assert result == {"update_available": True}
        assert g.call_args.args[0] == "/app/marketplace/plugins/auth/updates?current=1.0.0"
        assert g.call_args.kwargs.get("cache_key") is None

    @pytest.mark.asyncio
    async def test_check_update_unknown_returns_none(self, tmp_path):
        client = _make_simple_client(tmp_path)
        with patch.object(client, "_get", side_effect=MarketplaceError("nf", status=404)):
            assert await client.check_update("nope") is None

    @pytest.mark.asyncio
    async def test_check_update_requires_api_key(self, tmp_path):
        client = _make_simple_client(tmp_path, api_key="")
        with pytest.raises(MarketplaceError, match="api_key"):
            await client.check_update("auth")

    @pytest.mark.asyncio
    async def test_check_updates_batches_by_100(self, tmp_path):
        client = _make_simple_client(tmp_path)
        calls = []

        async def fake_post(path, body):
            calls.append((path, body))
            return {"services": [{"slug": i["slug"]} for i in body["services"]]}

        installed = {f"s{i}": "1.0.0" for i in range(150)}
        with patch.object(client, "_post", side_effect=fake_post):
            result = await client.check_updates(installed, kind="service")
        assert len(result) == 150
        assert [c[0] for c in calls] == ["/app/xservices/services/updates"] * 2
        assert [len(c[1]["services"]) for c in calls] == [100, 50]

    def test_http_error_carries_status(self, tmp_path):
        client = _make_simple_client(tmp_path)
        err = HTTPError("u", 409, "Conflict", {}, None)
        with patch("xcore.marketplace.client.urlopen", side_effect=err):
            with pytest.raises(MarketplaceError) as exc:
                client._http_get("https://mp.example.com/x")
        assert exc.value.status == 409
