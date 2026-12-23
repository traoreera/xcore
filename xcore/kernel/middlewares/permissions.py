"""
permissions.py — Middleware for plugin permission checks.
"""

from __future__ import annotations

from xcore.kernel.permissions.engine import PermissionDenied

from ..observability import get_logger
from .middleware import Middleware

logger = get_logger("xcore.runtime.middlewares.permissions")


class PermissionMiddleware(Middleware):
    def __init__(self, permissions):
        self._permissions = permissions

    def refuse(self, plugin_name, action, resource) -> dict | None:
        """
        Réponse de refus si le plugin n'a pas le droit d'exécuter `action`,
        sinon None. Sans `resource` explicite, la ressource est l'action.
        """
        resource = resource or f"{action}"
        try:
            self._permissions.check(plugin_name, resource, "execute")
        except PermissionDenied as e:
            logger.warning("call denied", plugin=plugin_name, error=str(e))
            return {"status": "error", "msg": str(e), "code": "permission_denied"}
        return None

    async def __call__(
        self, plugin_name, action, payload, next_call, handler, **kwargs
    ):
        refused = self.refuse(plugin_name, action, kwargs.get("resource"))
        if refused is not None:
            return refused
        return await next_call(plugin_name, action, payload, handler, **kwargs)
