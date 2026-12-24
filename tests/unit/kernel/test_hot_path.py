"""Chemin chaud d'un appel de plugin — ce que les optimisations ne doivent pas changer."""

from __future__ import annotations

import re

from xcore.kernel.middlewares.middleware import Middleware, MiddlewarePipeline
from xcore.kernel.middlewares.tracing import TracingMiddleware
from xcore.kernel.observability.metrics import MetricsRegistry
from xcore.kernel.observability.tracing import Tracer, _local_id

# ── Pipeline ────────────────────────────────────────────────────────────────


class _Tag(Middleware):
    def __init__(self, name: str, trace: list[str]) -> None:
        self._name, self._trace = name, trace

    async def __call__(self, plugin_name, action, payload, next_call, handler, **kw):
        self._trace.append(f">{self._name}")
        result = await next_call(plugin_name, action, payload, handler, **kw)
        self._trace.append(f"<{self._name}")
        return result


async def test_pipeline_keeps_order_arguments_and_result():
    trace: list[str] = []
    seen = {}

    async def final(plugin_name, action, payload, handler=None, **kw):
        seen.update(plugin=plugin_name, action=action, handler=handler, kw=kw)
        trace.append("final")
        return {"status": "ok", "payload": payload}

    pipeline = MiddlewarePipeline([_Tag("a", trace), _Tag("b", trace)], final)

    result = await pipeline.execute("p", "act", {"x": 1}, handler="H", tenant_id="t1")

    assert result == {"status": "ok", "payload": {"x": 1}}
    assert trace == [">a", ">b", "final", "<b", "<a"]
    assert seen == {
        "plugin": "p",
        "action": "act",
        "handler": "H",
        "kw": {"tenant_id": "t1"},
    }


async def test_pipeline_without_middleware_calls_the_final_handler():
    async def final(plugin_name, action, payload, handler=None, **kw):
        return {"status": "ok"}

    assert await MiddlewarePipeline([], final).execute("p", "a", {}) == {"status": "ok"}


async def test_a_middleware_can_short_circuit_the_chain():
    class _Deny(Middleware):
        async def __call__(
            self, plugin_name, action, payload, next_call, handler, **kw
        ):
            return {"status": "error", "code": "denied"}

    async def final(*a, **kw):
        raise AssertionError("le handler final ne doit pas être atteint")

    result = await MiddlewarePipeline([_Deny()], final).execute("p", "a", {})

    assert result["code"] == "denied"


# ── Identifiants de span locaux ─────────────────────────────────────────────


def test_local_ids_have_the_w3c_widths():
    assert re.fullmatch(r"[0-9a-f]{32}", _local_id(128))
    assert re.fullmatch(r"[0-9a-f]{16}", _local_id(64))


def test_local_spans_get_distinct_ids():
    tracer = Tracer(service_name="t")
    ids = set()
    for _ in range(200):
        with tracer.span("s") as span:
            ids.add((span.trace_id, span.span_id))
    assert len(ids) == 200


# ── Compteurs du TracingMiddleware ──────────────────────────────────────────


async def _ok(plugin_name, action, payload, handler, **kw):
    return {"status": "ok"}


async def _err(plugin_name, action, payload, handler, **kw):
    return {"status": "error"}


async def test_call_and_error_counters_still_count_per_plugin_and_action():
    metrics = MetricsRegistry()
    mw = TracingMiddleware(tracer=None, metrics=metrics)

    for _ in range(3):
        await mw("shop", "buy", {}, _ok, None)
    await mw("shop", "buy", {}, _err, None)
    await mw("shop", "list", {}, _ok, None)

    labels = {"plugin": "shop", "action": "buy"}
    assert metrics.counter("plugin_calls_total", labels=labels).value == 4
    assert metrics.counter("plugin_errors_total", labels=labels).value == 1
    assert (
        metrics.counter(
            "plugin_calls_total", labels={"plugin": "shop", "action": "list"}
        ).value
        == 1
    )


async def test_counter_cache_is_bounded_and_keeps_counting(monkeypatch):
    """`action` vient de l'appelant : le cache ne doit pas grossir sans limite."""
    metrics = MetricsRegistry()
    mw = TracingMiddleware(tracer=None, metrics=metrics)
    monkeypatch.setattr(TracingMiddleware, "_MAX_CACHED_COUNTERS", 8)

    for i in range(50):
        await mw("shop", f"a{i}", {}, _ok, None)
    await mw("shop", "a0", {}, _ok, None)

    assert len(mw._counters) <= 8
    assert (
        metrics.counter(
            "plugin_calls_total", labels={"plugin": "shop", "action": "a0"}
        ).value
        == 2
    )
