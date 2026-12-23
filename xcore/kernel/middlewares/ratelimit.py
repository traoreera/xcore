"""
ratelimit.py — Middleware for plugin rate limiting.
"""

from __future__ import annotations

from xcore.kernel.sandbox.limits import RateLimitExceeded

from .middleware import Middleware


class RateLimitMiddleware(Middleware):
    def __init__(self, rate):
        self._rate = rate

    def refuse(self, plugin_name) -> dict | None:
        """Réponse de refus si le quota du plugin est dépassé, sinon None."""
        try:
            self._rate.check(plugin_name)
        except RateLimitExceeded as e:
            return {"status": "error", "msg": str(e), "code": "rate_limit_exceeded"}
        return None

    async def __call__(
        self, plugin_name, action, payload, next_call, handler, **kwargs
    ):
        refused = self.refuse(plugin_name)
        if refused is not None:
            return refused
        return await next_call(plugin_name, action, payload, handler, **kwargs)
