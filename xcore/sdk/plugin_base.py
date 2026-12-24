"""
— Dataclasses du manifeste plugin.

PluginManifest est l'objet riche parsé par ManifestValidator.
Il remplace le _SimpleManifest pour les usages SDK complets.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..kernel.api.contract import ExecutionMode


@dataclass
class RateLimitConfig:
    """
    rate limite configuration configuration
    """

    calls: int = 100
    period_seconds: int = 60


@dataclass
class ResourceConfig:
    """
    Resource Configuration
    """

    timeout_seconds: int = 10
    max_memory_mb: int = 128
    max_disk_mb: int = 50
    # Handlers simultanés d'un plugin SANDBOXED. 1 = strictement série (défaut,
    # comportement historique). Au-delà, `handle()` peut être réentrant : le
    # plugin doit protéger son état partagé entre deux `await`.
    max_concurrency: int = 1
    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)


@dataclass
class HealthCheckConfig:
    """
    healh check config
    """

    enabled: bool = True
    interval_seconds: int = 30
    timeout_seconds: int = 3


@dataclass
class RetryConfig:
    """
    max retry for plugin
    """

    max_attempts: int = 1
    backoff_seconds: float = 0.0


@dataclass
class RuntimeConfig:
    health_check: HealthCheckConfig = field(default_factory=HealthCheckConfig)
    retry: RetryConfig = field(default_factory=RetryConfig)


@dataclass
class FilesystemConfig:
    allowed_paths: list[str] = field(default_factory=lambda: ["data/"])
    denied_paths: list[str] = field(default_factory=lambda: ["src/"])


@dataclass
class PluginDependency:
    """
    Dépendance d'un plugin vers un autre avec contrainte de version.

    Format YAML supporté:
        requires:
          - other_plugin                    # version="*" (n'importe quelle version)
          - name: other_plugin
            version: ">=2.0,<3.0"           # contrainte semver
    """

    name: str
    version_constraint: str = "*"  # * pour tout, ou >=2.0,<3.0 etc.

    def is_compatible(self, version: str) -> bool:
        """Vérifie si une version satisfait la contrainte."""
        if self.version_constraint == "*":
            return True
        return VersionConstraint(self.version_constraint).matches(version)

    def __hash__(self) -> int:
        return hash(self.name)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, PluginDependency):
            return self.name == other.name
        return self.name == other if isinstance(other, str) else False

    @classmethod
    def from_raw(cls, raw: str | dict) -> "PluginDependency":
        """
        Convertit un élément YAML de `requires` en PluginDependency.

        Formats supportés:
            - "plugin_name"
            - {name: plugin_name}
            - {name: plugin_name, version: ">=1.0,<2.0"}
        """

        if isinstance(raw, str):
            return cls(name=raw, version_constraint="*")

        if isinstance(raw, dict):
            name = raw.get("name")
            if not name:
                raise ValueError("Plugin dependency requires a 'name' field")

            version = raw.get("version", "*")
            return cls(name=name, version_constraint=version)

        raise TypeError(f"Invalid dependency format: {raw}")


@dataclass(frozen=True)
class ServiceRequirement:
    """
    Service qu'un plugin ATTEND, vérifié au chargement (#311).

        requires_services:
          - doctype_registry                # n'importe quelle version
          - name: doctype_writer
            version: ">=2"
    """

    name: str
    version_constraint: str = "*"

    def accepts(self, version: str | None) -> bool:
        """Vrai si `version` (celle que le fournisseur déclare) satisfait la contrainte."""
        if self.version_constraint == "*":
            return True
        if version is None:  # fournisseur sans version : ne satisfait qu'un « * »
            return False
        return VersionConstraint(self.version_constraint).matches(version)

    @classmethod
    def from_raw(cls, raw: str | dict) -> "ServiceRequirement":
        if isinstance(raw, str) and raw.strip():
            return cls(name=raw.strip())
        if isinstance(raw, dict) and raw.get("name"):
            constraint = str(raw.get("version", "*")).strip() or "*"
            if constraint != "*":
                VersionConstraint(constraint)  # lève ValueError si illisible
            return cls(name=str(raw["name"]), version_constraint=constraint)
        raise ValueError(
            f"service requis invalide : {raw!r} (attendu : nom, ou name/version)"
        )


@dataclass(frozen=True)
class ServiceProvision:
    """
    Service qu'un plugin FOURNIT, avec la version de son contrat (#311).

        provides_services:
          - name: doctype_writer
            version: "2.1"
    """

    name: str
    version: str | None = None

    @classmethod
    def from_raw(cls, raw: str | dict) -> "ServiceProvision":
        if isinstance(raw, str) and raw.strip():
            return cls(name=raw.strip())
        if isinstance(raw, dict) and raw.get("name"):
            version = raw.get("version")
            if version is not None:
                version = str(version).strip()
                VersionConstraint(version)  # même lecture que côté consommateur
            return cls(name=str(raw["name"]), version=version or None)
        raise ValueError(
            f"service fourni invalide : {raw!r} (attendu : nom, ou name/version)"
        )


class VersionConstraint:
    """Parse et évalue une contrainte de version semver."""

    def __init__(self, constraint: str) -> None:
        self._raw = constraint.strip()
        self._specs = self._parse(self._raw)

    def _parse(self, constraint: str) -> list[tuple[str, tuple[int, ...]]]:
        """Parse une contrainte comme '>=2.0,<3.0' en liste de specs."""
        specs = []
        parts = [p.strip() for p in constraint.split(",")]

        for part in parts:
            for op in (">=", "<=", ">", "<", "==", "!=", "^", "~"):
                if part.startswith(op):
                    version_str = part[len(op) :].strip()
                    version = self._to_tuple(version_str)
                    specs.append((op, version))
                    break
            else:
                # Pas d'opérateur = égalité exacte
                specs.append(("==", self._to_tuple(part)))
        return specs

    def _to_tuple(self, version: str) -> tuple[int, ...]:
        """Convertit '1.2.3' en (1, 2, 3)."""
        parts = version.lstrip("vV").split(".")
        nums = [int(p) for p in parts if p.isdigit()]
        if not nums:
            raise ValueError(f"version illisible : {version!r}")
        while len(nums) < 3:
            nums.append(0)
        return tuple(nums)

    def matches(self, version: str) -> bool:
        """Vérifie si 'version' satisfait cette contrainte."""
        target = self._to_tuple(version)

        for op, spec in self._specs:
            if op == "==" and target != spec:
                return False
            if op == "!=" and target == spec:
                return False
            if op == ">=" and not (target >= spec):
                return False
            if op == ">" and not (target > spec):
                return False
            if op == "<=" and not (target <= spec):
                return False
            if op == "<" and not (target < spec):
                return False
            if op == "^":
                # ^1.2.3 := >=1.2.3,<2.0.0
                if not (target >= spec):
                    return False
                if target[0] != spec[0]:
                    return False
            elif op == "~":
                # ~1.2.3 := >=1.2.3,<1.3.0
                if not (target >= spec):
                    return False
                if len(spec) >= 2 and target[0:2] != spec[0:2]:
                    return False
        return True


def parse_service_contract(raw: dict[str, Any], key: str, kind: type) -> list:
    """Lit `requires_services` / `provides_services` d'un manifeste brut."""
    items = raw.get(key) or []
    if not isinstance(items, list):
        raise ValueError(f"'{key}' doit être une liste")
    parsed = [kind.from_raw(item) for item in items]
    names = [item.name for item in parsed]
    if duplicates := sorted({n for n in names if names.count(n) > 1}):
        raise ValueError(f"'{key}' : service déclaré deux fois : {duplicates}")
    return parsed


@dataclass
class PluginManifest:
    """
    Représentation complète et typée d'un manifeste plugin.yaml.

    Champs obligatoires : name, version
    Tous les autres ont des valeurs par défaut.
    """

    name: str
    version: str
    plugin_dir: Path

    # Identité
    author: str = "unknown"
    description: str = ""
    framework_version: str = ">=2.0"
    entry_point: str = "src/main.py"
    execution_mode: ExecutionMode = ExecutionMode.SANDBOXED

    # Dépendances et imports
    requires: list[PluginDependency] = field(default_factory=list)
    # Contrat de services, vérifié au chargement (voir runtime/service_contracts.py).
    requires_services: list[ServiceRequirement] = field(default_factory=list)
    provides_services: list[ServiceProvision] = field(default_factory=list)
    # Paquets Python dont le plugin a besoin (`cryptography>=42`…), comparés à ses
    # imports par `xcore-plugin-check` et au chargement (#313).
    dependencies: list[str] = field(default_factory=list)
    allowed_imports: list[str] = field(default_factory=list)
    permissions: list[dict] = field(default_factory=list)
    # Plugins autorisés à appeler celui-ci via IPC (voir IPCAuthMiddleware) :
    # [] = deny-by-default, ["*"] = tous.
    allowed_callers: list[str] = field(default_factory=list)

    # Environnement
    env: dict[str, str] = field(default_factory=dict)

    # Ressources, runtime, filesystem
    resources: ResourceConfig = field(default_factory=ResourceConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    filesystem: FilesystemConfig = field(default_factory=FilesystemConfig)

    # Config arbitraire du plugin (bloc extra)
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_raw(
        cls,
        raw: dict[str, Any],
        mode: ExecutionMode,
        resolved_env: dict[str, str],
        requires: list[PluginDependency],
        plugin_dir: Path,
    ) -> "PluginManifest":
        res_raw = raw.get("resources", {})
        rt_raw = raw.get("runtime", {})
        fs_raw = raw.get("filesystem", {})
        rl_raw = res_raw.get("rate_limit", {})
        hc_raw = rt_raw.get("health_check", {})
        ret_raw = rt_raw.get("retry", {})

        known = {
            "name",
            "version",
            "author",
            "description",
            "framework_version",
            "entry_point",
            "execution_mode",
            "requires",
            "requires_services",
            "provides_services",
            "dependencies",
            "allowed_imports",
            "permissions",
            "allowed_callers",
            "env",
            "envconfiguration",
            "resources",
            "runtime",
            "filesystem",
        }
        extra = {k: v for k, v in raw.items() if k not in known}

        return cls(
            name=str(raw["name"]),
            version=str(raw["version"]),
            plugin_dir=plugin_dir,
            author=raw.get("author", "unknown"),
            description=raw.get("description", ""),
            framework_version=raw.get("framework_version", ">=2.0"),
            entry_point=raw.get("entry_point", "src/main.py"),
            execution_mode=mode,
            requires=requires,
            requires_services=parse_service_contract(
                raw, "requires_services", ServiceRequirement
            ),
            provides_services=parse_service_contract(
                raw, "provides_services", ServiceProvision
            ),
            dependencies=[str(d) for d in raw.get("dependencies") or []],
            allowed_imports=raw.get("allowed_imports", []),
            permissions=raw.get("permissions", []),
            allowed_callers=raw.get("allowed_callers", []),
            env=resolved_env,
            resources=ResourceConfig(
                timeout_seconds=res_raw.get("timeout_seconds", 10),
                max_memory_mb=res_raw.get("max_memory_mb", 128),
                max_disk_mb=res_raw.get("max_disk_mb", 50),
                max_concurrency=res_raw.get("max_concurrency", 1),
                rate_limit=RateLimitConfig(
                    calls=rl_raw.get("calls", 100),
                    period_seconds=rl_raw.get("period_seconds", 60),
                ),
            ),
            runtime=RuntimeConfig(
                health_check=HealthCheckConfig(
                    enabled=hc_raw.get("enabled", True),
                    interval_seconds=hc_raw.get("interval_seconds", 30),
                    timeout_seconds=hc_raw.get("timeout_seconds", 3),
                ),
                retry=RetryConfig(
                    max_attempts=ret_raw.get("max_attempts", 1),
                    backoff_seconds=ret_raw.get("backoff_seconds", 0.0),
                ),
            ),
            filesystem=FilesystemConfig(
                allowed_paths=fs_raw.get("allowed_paths", ["data/"]),
                denied_paths=fs_raw.get("denied_paths", ["src/"]),
            ),
            extra=extra,
        )

    def __repr__(self) -> str:
        return (
            f"<PluginManifest name='{self.name}' version='{self.version}' "
            f"mode={self.execution_mode.value}>"
        )
