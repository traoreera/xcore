"""
---Permission Evaluation Engine
The PermissionEngine is the singleton that:
    1. Loads PolicySets from manifests at startup
    2. Responds to authorization requests on every plugin call
    3. Emits audit events (allow/deny)
"""

from __future__ import annotations

from collections import OrderedDict, deque

from ..observability import get_logger
from .policies import PolicyEffect, PolicySet

logger = get_logger("xcore.permissions.engine")


class PermissionDenied(Exception):
    """Raise when a permission check fails."""


class PermissionEngine:
    """
    Central engine for permission evaluation.

    Usage:
    ```python
        engine = PermissionEngine()
        engine.load_from_manifest("my_plugin", manifest.permissions)

        # verify
        engine.check("my_plugin", resource="db.users", action="write")
        # → raise PermissionDenied if not allowed

        # Test without lever
        ok = engine.allows("my_plugin", "db.users", "write")
    ```
    """

    def __init__(
        self,
        events=None,
        max_audit=100_000,
        max_cache=10_000,
        audit_cache_hits: bool = True,
    ) -> None:
        self._policies: dict[str, PolicySet] = {}
        self._events = events
        self._audit_log: deque[dict] = deque(maxlen=max_audit)
        self._cache: OrderedDict[tuple[str, str, str], PolicyEffect] = OrderedDict()
        self._max_cache = max_cache
        # audit_cache_hits=False : n'ajoute plus d'entrée au journal pour les
        # cache hits (le check() reste identique, seul le append() est sauté).
        # Défaut True = comportement historique inchangé (journal complet).
        self._audit_cache_hits = audit_cache_hits

    def load_from_manifest(
        self, plugin_name: str, raw_permissions: list[dict] | None
    ) -> None:
        """load policies from manifest"""
        self._cache.clear()  # Invalidate cache on policy change
        if not raw_permissions:
            self._policies[plugin_name] = PolicySet.deny_all(plugin_name)
            logger.debug("no permissions declared, deny all", plugin=plugin_name)
        else:
            ps = PolicySet.from_list(plugin_name, raw_permissions)
            self._policies[plugin_name] = ps
            logger.debug(
                "permissions loaded", plugin=plugin_name, rules=len(ps.policies)
            )

    def grant_all(self, plugin_name: str) -> None:
        """Grant all permissions to a plugin."""
        self._cache.clear()  # Invalidate cache on policy change
        self._policies[plugin_name] = PolicySet.allow_all(plugin_name)

    def check(self, plugin_name: str, resource: str, action: str) -> None:
        """
        verify permission and raise PermissionDenied if not allowed.
        """
        cache_key = (plugin_name, resource, action)
        effect = self._cache.get(cache_key)

        if effect is None:
            # Cache miss: full evaluation + full audit (with events)
            effect = self._evaluate_and_cache(plugin_name, resource, action)
            self._audit(plugin_name, resource, action, effect, emit_event=True)
        else:
            # Cache hit: minimal audit (log entry only, no events)
            # This keeps audit_log complete while being fast
            self._audit(
                plugin_name, resource, action, effect, emit_event=False, cache_hit=True
            )

        if effect == PolicyEffect.DENY:
            raise PermissionDenied(
                f"[{plugin_name}] Accès refusé : {action} sur '{resource}'"
            )

    def allows(self, plugin_name: str, resource: str, action: str) -> bool:
        """Returns True if the plugin is allowed to perform the action on the resource."""
        cache_key = (plugin_name, resource, action)
        effect = self._cache.get(cache_key)

        if effect is None:
            # Évaluation directe sans passer par check() : évite de reconstruire
            # la clé de cache, un second lookup et une exception de contrôle de
            # flux sur le seul tour où le cache est froid.
            effect = self._evaluate_and_cache(plugin_name, resource, action)
            self._audit(plugin_name, resource, action, effect, emit_event=True)
        else:
            # Audit even on cache hit for allows() to keep log complete
            self._audit(
                plugin_name, resource, action, effect, emit_event=False, cache_hit=True
            )
        return effect == PolicyEffect.ALLOW

    def _evaluate_and_cache(
        self, plugin_name: str, resource: str, action: str
    ) -> PolicyEffect:
        ps = self._policies.get(plugin_name)
        if ps is None:
            logger.warning("no policy loaded, denying", plugin=plugin_name)
            effect = PolicyEffect.DENY
        else:
            effect = ps.evaluate(resource, action)

        cache_key = (plugin_name, resource, action)
        self._cache[cache_key] = effect
        self._cache.move_to_end(cache_key)
        while len(self._cache) > self._max_cache:
            self._cache.popitem(last=False)
        return effect

    def _evaluate(self, plugin_name: str, resource: str, action: str) -> PolicyEffect:
        # Legacy method kept for compatibility if used elsewhere
        cache_key = (plugin_name, resource, action)
        if cache_key in self._cache:
            return self._cache[cache_key]
        return self._evaluate_and_cache(plugin_name, resource, action)

    def _audit(
        self,
        plugin_name: str,
        resource: str,
        action: str,
        effect: PolicyEffect,
        emit_event: bool = True,
        cache_hit: bool = False,
    ) -> None:
        record = not cache_hit or self._audit_cache_hits
        emit = bool(emit_event and self._events)
        if record or emit:
            # L'entrée n'est construite que si quelqu'un la lit. Avec
            # `audit_cache_hits=False`, un succès de cache ne journalise rien :
            # elle était pourtant construite puis jetée à chaque vérification.
            entry = {
                "plugin": plugin_name,
                "resource": resource,
                "action": action,
                "effect": effect.value,
            }
            if record:
                self._audit_log.append(entry)

        # Only log warning or emit events on miss or deny
        if effect == PolicyEffect.DENY:
            logger.warning(
                "permission denied",
                plugin=plugin_name,
                action=action,
                resource=resource,
            )
        if emit:
            self._events.emit_sync(f"permission.{effect.value}", entry)

    def audit_log(self, plugin_name: str | None = None, limit: int = 100) -> list[dict]:
        """Returns the audit log, filtered by plugin name if provided, up to the limit."""
        from itertools import islice

        # Iterate in reverse to get the latest entries first
        it = reversed(self._audit_log)
        if plugin_name:
            it = (e for e in it if e["plugin"] == plugin_name)

        # Slice to the limit and return in chronological order
        results = list(islice(it, limit))
        results.reverse()
        return results

    def status(self) -> dict:
        return {
            "plugins": {name: ps.to_list() for name, ps in self._policies.items()},
            "audit_entries": len(self._audit_log),
        }
