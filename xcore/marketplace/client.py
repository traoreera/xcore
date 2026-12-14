"""
marketplace/client.py — Client HTTP du marketplace xcore (xcore-team/marketplace).

Configuration dans integration.yaml :
    marketplace:
      url: https://marketplace.xcorehub.dev   # origine du marketplace
      api_key: ${XCORE_MARKETPLACE_KEY}       # clé xdk_… (xcli login / devkeys)
      timeout: 10                             # timeout en secondes
      cache_ttl: 300                          # cache local du catalogue

Contrat réel (les deux catalogues ont la même forme) :
    plugins  : /app/marketplace/plugins
    services : /app/xservices/services

    GET  {catalog}?limit&offset&search&sort    → catalogue (public)
    GET  {catalog}/{slug}                      → détail + versions (public)
    GET  {catalog}/{slug}/updates?current=X    → état de mise à jour (X-API-Key)
    POST {catalog}/updates                     → vérification groupée (X-API-Key)

La clé part dans `X-API-Key` (jamais en `Authorization: Bearer`, que le
marketplace interprète comme un JWT utilisateur). Les vérifications de mise à
jour ne sont jamais mises en cache : un retrait (yank) doit se voir aussitôt.
Le téléchargement lui-même (signé HMAC, empreinte vérifiée) relève de xcli /
xcore-agent : `GET {catalog}/{slug}/install`.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

from ..kernel.observability import get_logger

logger = get_logger("xcore.marketplace.client")

DEFAULT_URL = "https://marketplace.xcorehub.dev"
DEFAULT_TIMEOUT = 10
CACHE_DIR = Path.home() / ".xcore" / "marketplace_cache"


CATALOGS = {
    "plugin": "/app/marketplace/plugins",
    "service": "/app/xservices/services",
}


class MarketplaceError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class MarketplaceClient:
    """
    Client HTTP générique pour le marketplace xcore.

    Lit sa configuration depuis XcoreConfig.raw["marketplace"].
    Supporte un cache local JSON pour réduire les appels réseau.

    Usage:
        client = MarketplaceClient(config)

        plugins = await client.list_plugins()
        results = await client.search("auth")
        plugin = await client.get_plugin("auth")
        state = await client.check_update("auth", current="1.2.0")
        states = await client.check_updates({"auth": "1.2.0"}, kind="plugin")
    """

    def __init__(self, config) -> None:
        raw_mkt = config.raw.get("marketplace", {})
        self._base_url = raw_mkt.get("url", DEFAULT_URL).rstrip("/")
        self._check_base_url_scheme()
        self._api_key = raw_mkt.get("api_key", "")
        self._timeout = raw_mkt.get("timeout", DEFAULT_TIMEOUT)
        self._cache_ttl = raw_mkt.get("cache_ttl", 300)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        CACHE_DIR.chmod(0o700)

    # ── API publique ──────────────────────────────────────────

    @staticmethod
    def _catalog(kind: str) -> str:
        try:
            return CATALOGS[kind]
        except KeyError:
            raise ValueError(
                f"Catalogue inconnu : {kind!r} (attendu : {', '.join(CATALOGS)})"
            ) from None

    async def list_plugins(
        self,
        page: int = 1,
        per_page: int = 20,
        *,
        search: str | None = None,
        sort: str = "newest",
        kind: str = "plugin",
    ) -> list[dict]:
        """Une page du catalogue (éléments publiés et visibles)."""
        per_page = max(1, min(per_page, 100))
        params = {
            "limit": per_page,
            "offset": (max(page, 1) - 1) * per_page,
            "sort": sort,
        }
        if search:
            params["search"] = search
        data = await self._get(
            f"{self._catalog(kind)}?{urlencode(params)}",
            cache_key=f"{kind}_list_{urlencode(params)}",
        )
        # Plugins : {items, total, …} ; services : liste brute.
        return data.get("items", []) if isinstance(data, dict) else list(data or [])

    async def trending(self, limit: int = 10, *, kind: str = "plugin") -> list[dict]:
        """Les plus téléchargés (plugins) ou installés (services)."""
        sort = "downloads" if kind == "plugin" else "installs"
        return await self.list_plugins(1, limit, sort=sort, kind=kind)

    async def search(self, query: str, *, kind: str = "plugin") -> list[dict]:
        """Recherche par nom ou description."""
        return await self.list_plugins(1, 50, search=query, kind=kind)

    async def get_plugin(self, name: str, *, kind: str = "plugin") -> dict | None:
        """Détail (avec versions et latest_version), ou None s'il n'existe pas
        ou n'est pas visible. Toute autre erreur est propagée."""
        try:
            return await self._get(
                f"{self._catalog(kind)}/{quote(name, safe='')}",
                cache_key=f"{kind}_{name}",
            )
        except MarketplaceError as e:
            if e.status == 404:
                return None
            raise

    async def get_versions(self, name: str, *, kind: str = "plugin") -> list[dict]:
        """Versions publiées (avec publish_status, is_yanked, merkle_root)."""
        detail = await self.get_plugin(name, kind=kind)
        return list((detail or {}).get("versions") or [])

    async def check_update(
        self, name: str, current: str | None = None, *, kind: str = "plugin"
    ) -> dict | None:
        """État de mise à jour d'un élément installé — jamais mis en cache.

        Renvoie notamment latest_version, latest_merkle_root (empreinte que
        le code installé doit avoir), update_available, must_update (version
        installée retirée) et downgrade. None si inconnu ou inaccessible.
        """
        self._require_api_key()
        path = f"{self._catalog(kind)}/{quote(name, safe='')}/updates"
        if current:
            path += "?" + urlencode({"current": current})
        try:
            return await self._get(path)
        except MarketplaceError as e:
            if e.status == 404:
                return None
            raise

    async def check_updates(
        self, installed: dict[str, str | None], *, kind: str = "plugin"
    ) -> list[dict]:
        """Vérification groupée {slug: version installée} — jamais mise en cache.

        Une entrée inaccessible porte `error` ("forbidden" / "not_found").
        """
        self._require_api_key()
        key = "plugins" if kind == "plugin" else "services"
        items = [
            {"slug": slug, "version": version} for slug, version in installed.items()
        ]
        results: list[dict] = []
        for start in range(0, len(items), 100):
            body = {key: items[start : start + 100]}
            data = await self._post(f"{self._catalog(kind)}/updates", body)
            results.extend(data.get(key, []))
        return results

    async def rate_plugin(self, name: str, score: int) -> dict:
        """Non disponible avec une clé API.

        La notation (POST {catalog}/{slug}/ratings) exige une session
        utilisateur (JWT), qu'un runtime ne détient pas : noter un plugin se
        fait depuis l'interface web du marketplace.
        """
        if not 1 <= score <= 5:
            raise ValueError(f"Score invalide : {score}. Valeurs : 1-5")
        raise MarketplaceError(
            "La notation exige une session utilisateur du marketplace : "
            "notez ce plugin depuis l'interface web."
        )

    def _require_api_key(self) -> None:
        if not self._api_key:
            raise MarketplaceError(
                "marketplace.api_key manquante : les vérifications de mise à jour "
                "exigent une clé API (xcli login)."
            )

    # ── HTTP ──────────────────────────────────────────────────

    def _check_base_url_scheme(self) -> None:
        """https obligatoire : la clé API part en Bearer, http l'expose.

        http reste toléré pour loopback (marketplace auto-hébergé local).
        """
        parsed = urlparse(self._base_url)
        if parsed.scheme == "https":
            return
        if parsed.scheme == "http" and parsed.hostname in (
            "localhost",
            "127.0.0.1",
            "::1",
        ):
            logger.warning(
                "marketplace en http sur loopback",
                url=self._base_url,
            )
            return
        raise MarketplaceError(
            f"marketplace.url doit être en https "
            f"(http toléré uniquement sur localhost), reçu : {self._base_url!r}"
        )

    async def _get(self, path: str, cache_key: str | None = None) -> Any:
        import asyncio

        # Cache local
        if cache_key:
            cached = self._read_cache(cache_key)
            if cached is not None:
                return cached

        url = self._base_url + path
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(None, lambda: self._http_get(url))

        if cache_key:
            self._write_cache(cache_key, data)

        return data

    async def _post(self, path: str, body: dict) -> Any:
        import asyncio

        url = self._base_url + path
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: self._http_post(url, body))

    def _http_get(self, url: str) -> Any:
        scheme = urlparse(url).scheme
        if scheme not in ("http", "https"):
            raise MarketplaceError(
                f"Security: protocol '{scheme}' not authorized for {url}"
            )
        req = Request(url, headers=self._headers())
        try:
            with urlopen(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            raise MarketplaceError(f"HTTP {e.code} : {url}", status=e.code) from e
        except URLError as e:
            raise MarketplaceError(f"Connection failed: {e.reason}") from e
        except Exception as e:
            raise MarketplaceError(f"Network error: {e}") from e

    def _http_post(self, url: str, body: dict) -> Any:
        scheme = urlparse(url).scheme
        if scheme not in ("http", "https"):
            raise MarketplaceError(
                f"Security: protocol '{scheme}' not authorized for {url}"
            )
        data = json.dumps(body).encode("utf-8")
        req = Request(
            url,
            data=data,
            headers={
                **self._headers(),
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            raise MarketplaceError(f"HTTP {e.code} : {url}", status=e.code) from e
        except URLError as e:
            raise MarketplaceError(f"Connection failed: {e.reason}") from e

    def _headers(self) -> dict:
        h = {"Accept": "application/json", "User-Agent": "xcore-runtime"}
        if self._api_key:
            h["X-API-Key"] = self._api_key
        return h

    # ── Cache local ───────────────────────────────────────────

    def _cache_path(self, key: str) -> Path:
        safe_key = "".join(c if c.isalnum() or c in "-_" else "_" for c in key)
        return CACHE_DIR / f"{safe_key}.json"

    def _read_cache(self, key: str) -> Any | None:
        path = self._cache_path(key)
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text())
            if time.time() - raw.get("_ts", 0) > self._cache_ttl:
                return None
            return raw.get("data")
        except Exception:
            return None

    def _write_cache(self, key: str, data: Any) -> None:
        path = self._cache_path(key)
        try:
            path.write_text(json.dumps({"_ts": time.time(), "data": data}))
            path.chmod(0o600)
        except Exception:
            pass

    def invalidate_cache(self, key: str | None = None) -> None:
        """Vide le cache local (tout ou clé spécifique)."""
        if key:
            self._cache_path(key).unlink(missing_ok=True)
        else:
            for f in CACHE_DIR.glob("*.json"):
                f.unlink(missing_ok=True)
