"""
ConfigLoader v2 — load xcore.yaml with :
  - substitution ${ENV_VAR}
  - overloads XCORE__SECTION__KEY=value
  - default values
  - secret_key automatically converted to bytes
"""

from __future__ import annotations

import dataclasses
import os
import types
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

from ..kernel.observability import get_logger
from .helper import _resolve
from .sections import (
    AppConfig,
    CacheConfig,
    CORSConfig,
    DatabaseConfig,
    EphemeralConfig,
    KeysConfig,
    LoggingConfig,
    MarketplaceConfig,
    MetricsConfig,
    MiddlewareConfig,
    ObservabilityConfig,
    OutboxConfig,
    PluginConfig,
    SchedulerConfig,
    SecurityConfig,
    ServicesConfig,
    TenancyConfig,
    TracingConfig,
    WorkerConfig,
    XcoreConfig,
    public_path_problem,
)

logger = get_logger("xcore.config")

# Clés lues ailleurs que dans une dataclass de section — connues, donc pas signalées.
_EXTRA_KEYS: dict[type, frozenset[str]] = {
    AppConfig: frozenset({"dotenv"}),  # lu par ConfigLoader._load_dotenv
}

# Clés acceptées par la dataclass mais que rien ne lit : les signaler, avec le bon endroit.
_IGNORED_KEYS: dict[tuple[type, str], str] = {
    (PluginConfig, "tenancy"): "utiliser la section racine `tenancy:`",
    (XcoreConfig, "raw"): "champ interne",
}


def _section_of(tp: Any) -> tuple[str, type] | None:
    """Dit si un type de champ porte une section : ("one"|"map", dataclass), sinon None."""
    if dataclasses.is_dataclass(tp) and isinstance(tp, type):
        return "one", tp
    origin = get_origin(tp)
    if origin in (Union, types.UnionType):
        for arg in get_args(tp):
            if found := _section_of(arg):
                return found
    elif origin is dict:
        args = get_args(tp)
        if len(args) == 2 and dataclasses.is_dataclass(args[1]):
            return "map", args[1]
    return None


def _flag(value: Any, *, default: bool) -> bool:
    """
    Un interrupteur de configuration, y compris écrit en chaîne.

    `fast_call_route: "${XCORE_FAST}"` ou un `"false"` entre guillemets arrivent
    ici en chaîne : toute chaîne non vide étant « vraie », l'interrupteur restait
    alors enclenché quoi qu'on y écrive.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    return default


def unknown_config_keys(
    raw: Any, section: type = XcoreConfig, path: str = ""
) -> list[tuple[str, str]]:
    """
    Liste les clés de configuration que rien ne lira : `[(chemin, raison), ...]`.

    Une clé inconnue était jetée sans un mot : `observability.logging.enabled: false`
    laissait les logs allumés, `services.scheduler.pickle_protocol` n'a jamais rien fait
    (#315). Le contrôle se déduit des dataclasses de `sections.py` — un champ ajouté
    là-bas est connu ici sans autre geste. Les dictionnaires libres (`extensions`,
    `connect_args`, `snapshot`, `jobs`…) ne sont pas descendus.
    """
    if not isinstance(raw, dict):
        return []
    hints = get_type_hints(section)
    extra = _EXTRA_KEYS.get(section, frozenset())
    found: list[tuple[str, str]] = []
    for key, value in raw.items():
        where = f"{path}.{key}" if path else str(key)
        if reason := _IGNORED_KEYS.get((section, key)):
            found.append((where, f"ignorée — {reason}"))
            continue
        if key in extra:
            continue
        if key not in hints:
            found.append((where, "clé inconnue"))
            continue
        nested = _section_of(hints[key])
        if nested is None:
            continue
        kind, cls = nested
        if kind == "one":
            found.extend(unknown_config_keys(value, cls, where))
        elif isinstance(value, dict):
            for name, item in value.items():
                found.extend(unknown_config_keys(item, cls, f"{where}.{name}"))
    return found


class ConfigLoader:
    """
    Charge xcore.yaml (ou xcore.json) et expose une XcoreConfig typée.

    Resolution process:
      1. Read YAML / JSON
      2. Injection .env
      3. Substitution ${VAR}
      4. Overloads XCORE__SECTION__KEY
      5. Parsing dataclasses
    """

    DEFAULT_PATHS = [
        Path("integration.yaml"),
        Path("integration.json"),
        Path("config/integration.json"),
        Path("config/integration.yaml"),
    ]

    @classmethod
    def load(cls, path: str | Path | None = None) -> XcoreConfig:
        raw = cls._read(path)
        cls._load_dotenv(raw)
        raw = _resolve(raw)
        raw = cls._apply_env_overrides(raw)
        return cls._parse(raw)

    @classmethod
    def _read(cls, path: str | Path | None) -> dict[str, Any]:
        candidates = [Path(path)] if path else cls.DEFAULT_PATHS
        for candidate in candidates:
            if not candidate.exists():
                continue
            suffix = candidate.suffix.lower()
            try:
                if suffix in (".yaml", ".yml"):
                    from ..kernel import yamlio

                    with open(candidate, encoding="utf-8") as f:
                        data = yamlio.safe_load(f) or {}
                else:
                    import json

                    with open(candidate, encoding="utf-8") as f:
                        data = json.load(f)
                logger.info("config file loaded", path=str(candidate))
                return data
            except ImportError:
                logger.warning("pyyaml not installed — pip install pyyaml")
                return {}
            except Exception as e:
                logger.error("error reading %s", candidate)
                logger.warning("using empty dict", exc_info=e)
                return {}
        logger.info("No config file found. Using defaults.")
        return {}

    @classmethod
    def _load_dotenv(cls, raw: dict[str, Any]) -> None:
        dotenv_file = raw.get("app", {}).get("dotenv")
        if not dotenv_file:
            return
        path = Path(dotenv_file)
        if not path.exists():
            logger.warning("dotenv file not found", path=str(path))
            return
        try:
            from dotenv import load_dotenv

            load_dotenv(dotenv_path=path, override=False)
            logger.info(".env loaded")
        except ImportError:
            logger.warning("python-dotenv not installed — pip install python-dotenv")

    @classmethod
    def _apply_env_overrides(cls, raw: dict[str, Any]) -> dict[str, Any]:
        prefix = "XCORE__"
        for key, value in os.environ.items():
            if not key.startswith(prefix):
                continue
            parts = key[len(prefix) :].lower().split("__")
            target = raw
            for part in parts[:-1]:
                target = target.setdefault(part, {})
            if isinstance(value, str):
                if value.lower() in ("true", "1", "yes"):
                    value = True
                elif value.lower() in ("false", "0", "no"):
                    value = False
                elif value.isdigit():
                    value = int(value)
            target[parts[-1]] = value
        return raw

    @classmethod
    def _warn_unknown_keys(cls, raw: dict[str, Any]) -> None:
        """Dire UNE fois, au chargement, quelles clés écrites ne seront lues par personne."""
        try:
            unknown = unknown_config_keys(raw)
        except (
            Exception
        ) as e:  # noqa: BLE001 - un contrôle de confort ne bloque pas le boot
            logger.debug("unknown-key check skipped", error=str(e))
            return
        for where, reason in unknown:
            logger.warning(
                "configuration: clé sans effet",
                key=where,
                reason=reason,
                hint="faute de frappe, ou option qui n'existe pas dans cette version",
            )

    @classmethod
    def _parse(cls, raw: dict[str, Any]) -> XcoreConfig:
        cls._warn_unknown_keys(raw)
        return XcoreConfig(
            app=cls._parse_app(raw.get("app", {})),
            plugins=cls._parse_plugins(raw.get("plugins", {})),
            services=cls._parse_services(raw.get("services", {})),
            observability=cls._parse_observability(raw.get("observability", {})),
            security=cls._parse_security(raw.get("security", {})),
            marketplace=cls._parse_marketplace(raw.get("marketplace", {})),
            middleware=cls._parse_middleware(raw.get("middleware", {})),
            tenancy=cls._parse_tenancy(raw.get("tenancy", {})),
            cors=cls._parse_cors(raw.get("cors", {})),
            raw=raw,
        )

    @staticmethod
    def _parse_app(d: dict) -> AppConfig:
        from .sections import FastAPIConfig, ServerConfig

        sk = d.get("secret_key", "change-me-in-production")
        if isinstance(sk, str):
            sk = sk.encode()

        fapi_raw = d.get("fastapi", {})
        fapi = FastAPIConfig(
            **{
                k: v
                for k, v in fapi_raw.items()
                if k in FastAPIConfig.__dataclass_fields__
            }
        )

        srv_raw = d.get("server", {})
        srv = ServerConfig(
            **{
                k: v
                for k, v in srv_raw.items()
                if k in ServerConfig.__dataclass_fields__
            }
        )

        return AppConfig(
            name=d.get("name", "xcore-app"),
            env=d.get("env", "development"),
            debug=d.get("debug", False),
            secret_key=sk,
            plugin_prefix=d.get("plugin_prefix", "/plugin"),
            plugin_tags=d.get("plugin_tags", []),
            server_key=d.get("server_key", "change-me-in-production"),
            server_key_iterations=d.get("server_key_iterations", 100000),
            admin_key=d.get("admin_key"),
            fast_call_route=_flag(d.get("fast_call_route", True), default=True),
            fastapi=fapi,
            server=srv,
        )

    @staticmethod
    def _parse_plugins(d: dict) -> PluginConfig:
        sk = d.get("secret_key", "change-me-in-production")
        if isinstance(sk, str):
            sk = sk.encode()
        return PluginConfig(
            directory=d.get("directory", "./plugins"),
            secret_key=sk,
            strict_trusted=d.get("strict_trusted", True),
            interval=d.get("interval", 2),
            entry_point=d.get("entry_point", "src/main.py"),
            gc_after_unload=d.get("gc_after_unload", True),
            gc_freeze_baseline=d.get("gc_freeze_baseline", True),
            check_dependencies=d.get("check_dependencies", True),
            loop_block_warn_ms=d.get("loop_block_warn_ms", 250),
            fused_call_path=d.get("fused_call_path", True),
            snapshot=d.get(
                "snapshot",
                {
                    "extensions": [".log", ".pyc", ".html"],
                    "filenames": ["__pycache__", "__init__.py", ".env"],
                    "hidden": True,
                },
            ),
            ephemeral=EphemeralConfig.from_dict(d.get("ephemeral", {})),
        )

    @classmethod
    def _parse_middleware(cls, d: list) -> list[MiddlewareConfig]:
        from .sections import MiddleParams

        if not isinstance(d, list):
            return []

        result = []
        for mw in d:
            if not isinstance(mw, dict) or "name" not in mw:
                logger.warning("invalid middleware config, skipped", middleware=str(mw))
                continue
            raw_params = mw.get("config", [])
            if isinstance(raw_params, list):
                params = [
                    MiddleParams(
                        type=p.get("type", "external"),
                        name=p.get("name", ""),
                        value=p.get("value"),
                    )
                    for p in raw_params
                    if isinstance(p, dict)
                ]
            else:
                params = []
            result.append(
                MiddlewareConfig(
                    name=mw["name"],
                    module=mw.get("module"),
                    config=params,
                )
            )
        return result

    # parser cors

    @classmethod
    def _parse_cors(cls, d: dict) -> CORSConfig:
        return CORSConfig.from_dict(d)

    @classmethod
    def _parse_services(cls, d: dict) -> ServicesConfig:
        dbs: dict[str, DatabaseConfig] = {
            name: DatabaseConfig(
                name=name,
                type=cfg.get("type", "sqlite"),
                url=cfg.get("url", "sqlite:///./xcore.db"),
                pool_size=cfg.get("pool_size", 5),
                max_overflow=cfg.get("max_overflow", 10),
                echo=cfg.get("echo", False),
                database=cfg.get("database"),
                max_connections=cfg.get("max_connections"),
                pool_pre_ping=cfg.get("pool_pre_ping", True),
                pool_recycle=cfg.get("pool_recycle", 1800),
                pool_timeout=cfg.get("pool_timeout", 30),
                pool_reset_on_return=cfg.get("pool_reset_on_return", "rollback"),
                connect_args=cfg.get("connect_args", {}),
                isolation_level=cfg.get("isolation_level"),
                execution_options=cfg.get("execution_options", {}),
            )
            for name, cfg in d.get("databases", {}).items()
        }
        c = d.get("cache", {})
        cache = CacheConfig(
            backend=c.get("backend", "memory"),
            ttl=c.get("ttl", 300),
            max_size=c.get("max_size", 1000),
            url=c.get("url"),
        )
        s = d.get("scheduler", {})
        scheduler = SchedulerConfig(
            enabled=s.get("enabled", True),
            backend=s.get("backend", "memory"),
            url=s.get("url", "redis://localhost:6379/0"),
            database=s.get("database"),
            lock_min_hold_seconds=s.get("lock_min_hold_seconds", 1.0),
            timezone=s.get("timezone", "UTC"),
            misfire_grace_time=s.get("misfire_grace_time", 60),
            jobs=s.get("jobs", []),
        )
        k = d.get("keys") or {}
        keys = KeysConfig(
            enabled=k.get("enabled", False),
            master_key=k.get("master_key"),
            master_keys=k.get("master_keys") or {},
            store=k.get("store", "file"),
            path=k.get("path", ".xcore/key_versions.json"),
            database=k.get("database"),
            refresh_seconds=k.get("refresh_seconds", 60.0),
        )
        o = d.get("outbox") or {}
        outbox = OutboxConfig(
            **{
                name: o[name]
                for name in OutboxConfig.__dataclass_fields__  # type: ignore[attr-defined]
                if name in o
            }
        )
        xworker_raw = d.get("xworker")
        celery_raw = d.get("celery")

        if xworker_raw is None and celery_raw is not None:
            xworker_raw = celery_raw

        xworker = WorkerConfig.from_dict(xworker_raw or {})
        celery = WorkerConfig.from_dict(celery_raw or {}) if celery_raw else None
        return ServicesConfig(
            databases=dbs,
            cache=cache,
            scheduler=scheduler,
            keys=keys,
            outbox=outbox,
            extensions=d.get("extensions", {}),
            xworker=xworker,
            celery=celery,
        )

    @staticmethod
    def _parse_observability(d: dict) -> ObservabilityConfig:
        lg = d.get("logging", {})
        mt = d.get("metrics", {})
        tr = d.get("tracing", {})
        return ObservabilityConfig(
            logging=LoggingConfig(
                enabled=lg.get("enabled", True),
                level=lg.get("level", "INFO"),
                output=lg.get("output", "text"),
                format=lg.get(
                    "format", "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
                ),
                file=lg.get("file"),
                max_bytes=lg.get("max_bytes", 10_485_760),
                backup_count=lg.get("backup_count", 5),
            ),
            metrics=MetricsConfig(
                enabled=mt.get("enabled", False),
                backend=mt.get("backend", "memory"),
                prefix=mt.get("prefix", "xcore"),
            ),
            tracing=TracingConfig(
                enabled=tr.get("enabled", False),
                backend=tr.get("backend", "noop"),
                service_name=tr.get("service_name", "xcore"),
                endpoint=tr.get("endpoint"),
                max_local_spans=tr.get("max_local_spans", 1000),
            ),
        )

    @staticmethod
    def _parse_security(d: dict) -> SecurityConfig:
        return SecurityConfig(
            allowed_imports=d.get("allowed_imports", []),
            forbidden_imports=d.get("forbidden_imports", []),
            rate_limit_default=d.get(
                "rate_limit_default", {"calls": 100, "period_seconds": 60}
            ),
        )

    @staticmethod
    def _parse_marketplace(d: dict) -> MarketplaceConfig:
        return MarketplaceConfig(
            url=d.get("url", "https://marketplace.xcorehub.dev"),
            api_key=d.get("api_key", ""),
            timeout=d.get("timeout", 10),
            cache_ttl=d.get("cache_ttl", 300),
        )

    @staticmethod
    def _parse_tenancy(d: dict) -> TenancyConfig:
        raw_public = d.get("public_paths", ()) or ()
        if isinstance(raw_public, str):
            # Une chaîne n'est pas une liste : « /a » deviendrait {/, a}. On le dit plutôt que de le deviner.
            raise ValueError(
                "tenancy.public_paths : une liste de chemins est attendue, pas une chaîne"
            )
        public_paths = tuple(raw_public)
        for pattern in public_paths:
            if problem := public_path_problem(pattern):
                raise ValueError(f"tenancy.public_paths : {problem}")
        claim = d.get("tenant_claim")
        if claim is not None and (not isinstance(claim, str) or not claim):
            raise ValueError("tenancy.tenant_claim : un nom de claim non vide, ou rien")
        return TenancyConfig(
            enabled=d.get("enabled", False),
            header=d.get("header", "X-Tenant-ID"),
            subdomain=d.get("subdomain", False),
            public_paths=public_paths,
            tenant_claim=claim,
            default_tenant=d.get("default_tenant", "default"),
            isolate_cache=d.get("isolate_cache", True),
            isolate_db=d.get("isolate_db", True),
            isolate_scheduler=d.get("isolate_scheduler", False),
            enforce_ipc=d.get("enforce_ipc", True),
        )


# ── Singleton global ──────────────────────────────────────────

_config: XcoreConfig | None = None


def get_config(path: str | Path | None = None) -> XcoreConfig:
    global _config
    if _config is None:
        _config = ConfigLoader.load(path)
    return _config


def reload_config(path: str | Path | None = None) -> XcoreConfig:
    global _config
    _config = ConfigLoader.load(path)
    return _config
