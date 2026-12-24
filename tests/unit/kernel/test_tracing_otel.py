"""Tests for the OpenTelemetry-backed Tracer, context propagation and TraceContextMiddleware."""

import pytest


def _make_otel_tracer(service_name="svc-test"):
    from xcore.configurations.sections import TracingConfig
    from xcore.kernel.observability.tracing import Tracer

    return Tracer(service_name, TracingConfig(enabled=True, backend="opentelemetry"))


class TestOtelBackedTracer:
    def test_span_produces_real_otel_ids(self):
        tracer = _make_otel_tracer()
        with tracer.span("op") as span:
            pass
        # 128-bit trace_id (32 hex chars) / 64-bit span_id (16 hex chars),
        # non-null (all-zero would mean an invalid/no-op span context).
        assert len(span.trace_id) == 32
        assert len(span.span_id) == 16
        assert int(span.trace_id, 16) != 0
        assert int(span.span_id, 16) != 0

    def test_nested_spans_share_trace_id(self):
        tracer = _make_otel_tracer()
        with tracer.span("parent") as parent:
            with tracer.span("child") as child:
                pass
        assert child.trace_id == parent.trace_id
        assert child.span_id != parent.span_id

    def test_span_error_sets_otel_status(self):
        tracer = _make_otel_tracer()
        with pytest.raises(ValueError):
            with tracer.span("op") as span:
                raise ValueError("boom")
        assert span.status == "error"

    def test_disabled_config_falls_back_to_noop(self):
        from xcore.configurations.sections import TracingConfig
        from xcore.kernel.observability.tracing import Tracer

        tracer = Tracer("svc", TracingConfig(enabled=False, backend="opentelemetry"))
        with tracer.span("op") as span:
            pass
        # noop path: random uuid ids, no real correlation expected
        assert len(span.trace_id) == 32


class TestTraceContextPropagation:
    def test_inject_extract_round_trip(self):
        from xcore.kernel.observability.tracing import (
            extract_trace_context,
            inject_trace_context,
        )

        tracer = _make_otel_tracer("svc-a")

        carrier: dict[str, str] = {}
        with tracer.span("parent") as parent_span:
            inject_trace_context(carrier)

        assert "traceparent" in carrier

        ctx = extract_trace_context(carrier)
        with tracer.span("child", context=ctx) as child_span:
            pass

        assert child_span.trace_id == parent_span.trace_id

    def test_extract_empty_carrier_does_not_raise(self):
        from xcore.kernel.observability.tracing import extract_trace_context

        ctx = extract_trace_context({})
        assert ctx is not None

    def test_inject_without_any_context_skips_the_propagators(self, monkeypatch):
        """
        Appelé à chaque appel sandbox : sans span ni baggage il n'y a rien à
        injecter, et traverser les propagateurs pour le constater coûtait
        ~0,9 µs par appel.
        """
        from xcore.kernel.observability import tracing

        calls = []
        monkeypatch.setattr(tracing, "_otel_inject", calls.append)
        carrier: dict[str, str] = {}

        tracing.inject_trace_context(carrier)

        assert carrier == {} and calls == []

    def test_inject_with_an_active_span_goes_through_the_propagators(self, monkeypatch):
        from xcore.kernel.observability import tracing

        calls = []
        monkeypatch.setattr(tracing, "_otel_inject", calls.append)
        carrier: dict[str, str] = {}

        with _make_otel_tracer("svc-a").span("parent"):
            tracing.inject_trace_context(carrier)

        assert calls == [carrier]

    def test_inject_carries_baggage_even_without_a_span(self):
        """Le raccourci teste le contexte entier, pas seulement le span."""
        from opentelemetry import baggage
        from opentelemetry import context as otel_context

        from xcore.kernel.observability.tracing import inject_trace_context

        token = otel_context.attach(baggage.set_baggage("tenant", "acme"))
        try:
            carrier: dict[str, str] = {}
            inject_trace_context(carrier)
        finally:
            otel_context.detach(token)

        assert carrier == {"baggage": "tenant=acme"}


class TestWorkerTraceIdParsing:
    def test_none_carrier(self):
        from xcore.kernel.sandbox.worker import _trace_id_from_carrier

        assert _trace_id_from_carrier(None) is None

    def test_empty_carrier(self):
        from xcore.kernel.sandbox.worker import _trace_id_from_carrier

        assert _trace_id_from_carrier({}) is None

    def test_malformed_traceparent(self):
        from xcore.kernel.sandbox.worker import _trace_id_from_carrier

        assert _trace_id_from_carrier({"traceparent": "not-a-traceparent"}) is None

    def test_valid_traceparent(self):
        from xcore.kernel.sandbox.worker import _trace_id_from_carrier

        tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        assert (
            _trace_id_from_carrier({"traceparent": tp})
            == "4bf92f3577b34da6a3ce929d0e0e4736"
        )


class TestTraceContextMiddleware:
    def test_incoming_traceparent_becomes_span_parent(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from xcore.configurations.sections import TracingConfig
        from xcore.kernel.observability.http_middleware import TraceContextMiddleware
        from xcore.kernel.observability.tracing import Tracer

        app = FastAPI()
        app.add_middleware(TraceContextMiddleware)

        tracer = Tracer(
            "http-svc", TracingConfig(enabled=True, backend="opentelemetry")
        )
        captured: dict[str, str] = {}

        @app.get("/ping")
        async def ping():
            with tracer.span("handler") as span:
                captured["trace_id"] = span.trace_id
            return {"ok": True}

        client = TestClient(app)
        incoming_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
        traceparent = f"00-{incoming_trace_id}-00f067aa0ba902b7-01"

        resp = client.get("/ping", headers={"traceparent": traceparent})

        assert resp.status_code == 200
        assert captured["trace_id"] == incoming_trace_id

    def test_no_traceparent_header_does_not_break_request(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from xcore.kernel.observability.http_middleware import TraceContextMiddleware

        app = FastAPI()
        app.add_middleware(TraceContextMiddleware)

        @app.get("/ping")
        async def ping():
            return {"ok": True}

        client = TestClient(app)
        resp = client.get("/ping")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}


class TestTracerShutdown:
    """Placé en dernier : le TracerProvider OTel est un singleton par process
    (voir `_provider_configured`), donc shutdown() a un effet global — les
    autres tests de ce fichier ne dépendent que de trace_id/span_id/status,
    jamais du succès de l'export, donc l'ordre ne les affecte pas."""

    def test_noop_tracer_shutdown_is_safe(self):
        from xcore.kernel.observability.tracing import Tracer

        Tracer("svc").shutdown()  # pas de backend OTel configuré — ne doit pas lever

    def test_otel_tracer_shutdown_is_safe(self):
        tracer = _make_otel_tracer("svc-shutdown-test")
        with tracer.span("final"):
            pass
        tracer.shutdown()
        tracer.shutdown()  # idempotent


# ── Portée d'un span OpenTelemetry (`_OtelSpanScope`) ───────────────────────
#
# La portée ouvre le span par `start_span` et le rend courant à la main, au
# lieu du `start_as_current_span` du SDK. Ces tests la comparent à ce que le
# SDK produit lui-même pour le même scénario : c'est lui la référence.


def _private_tracer(sampler=None):
    """Un Tracer xcore branché sur un TracerProvider privé, lisible en mémoire."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from xcore.kernel.observability.tracing import Tracer

    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=sampler)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = Tracer("svc-scope")
    tracer._otel_tracer = provider.get_tracer("svc-scope")
    return tracer, exporter


def _shape(span) -> dict:
    """Ce qu'un collecteur voit d'un span, hors identifiants et horodatages."""
    return {
        "name": span.name,
        "attributes": dict(span.attributes),
        "status": (span.status.status_code.name, span.status.description),
        "events": [
            (
                e.name,
                e.attributes.get("exception.type"),
                e.attributes.get("exception.message"),
            )
            for e in span.events
        ],
        "has_parent": span.parent is not None,
    }


def _reference(otel_tracer, name, attrs, body, context=None):
    """Le même scénario, écrit avec `start_as_current_span` du SDK."""
    from opentelemetry.trace import Status, StatusCode

    kwargs = {} if context is None else {"context": context}
    with otel_tracer.start_as_current_span(name, **kwargs) as span:
        for key, value in attrs.items():
            span.set_attribute(key, value)
        try:
            body()
        except Exception as exc:
            span.set_status(Status(StatusCode.ERROR))
            span.set_attribute("error.message", str(exc))
            raise


class _Boom(Exception):
    pass


def _raise_boom():
    raise _Boom("ça casse")


class TestOtelSpanScope:
    @pytest.mark.parametrize(
        "attrs",
        [
            {},
            {"plugin": "shop", "action": "list"},
            {"n": 3, "ratio": 0.5, "ok": True, "tags": ["a", "b"]},
            {"refusé": {"un": "dict"}, "gardé": "oui"},
        ],
    )
    def test_a_span_is_exported_like_the_sdk_would(self, attrs):
        tracer, exporter = _private_tracer()

        with tracer.span("op", **attrs):
            pass
        _reference(tracer._otel_tracer, "op", attrs, lambda: None)

        ours, theirs = exporter.get_finished_spans()
        assert _shape(ours) == _shape(theirs)

    def test_an_exception_is_recorded_like_the_sdk_would(self):
        tracer, exporter = _private_tracer()

        with pytest.raises(_Boom):
            with tracer.span("op", plugin="shop") as span:
                _raise_boom()
        with pytest.raises(_Boom):
            _reference(tracer._otel_tracer, "op", {"plugin": "shop"}, _raise_boom)

        ours, theirs = exporter.get_finished_spans()
        assert _shape(ours) == _shape(theirs)
        assert _shape(ours)["status"] == ("ERROR", "_Boom: ça casse")
        ((event, kind, message),) = _shape(ours)["events"]
        assert (event, message) == ("exception", "ça casse")
        assert kind.endswith("_Boom")
        assert span.status == "error"
        assert span.attributes["error.message"] == "ça casse"

    def test_a_cancellation_ends_the_span_without_marking_it(self):
        import asyncio

        tracer, exporter = _private_tracer()

        with pytest.raises(asyncio.CancelledError):
            with tracer.span("op") as span:
                raise asyncio.CancelledError()

        (ours,) = exporter.get_finished_spans()
        assert ours.status.status_code.name == "UNSET"
        assert ours.events == ()
        assert span.status == "ok"

    def test_the_span_is_current_inside_the_scope_only(self):
        from opentelemetry import trace

        tracer, exporter = _private_tracer()
        before = trace.get_current_span()

        with tracer.span("outer") as outer:
            assert trace.get_current_span() is outer._otel_span
            with tracer.span("inner") as inner:
                assert trace.get_current_span() is inner._otel_span
            assert trace.get_current_span() is outer._otel_span
        assert trace.get_current_span() is before

        inner_span, outer_span = exporter.get_finished_spans()
        assert inner_span.parent.span_id == outer_span.context.span_id
        assert inner_span.context.trace_id == outer_span.context.trace_id
        assert outer_span.parent is None

    def test_the_context_is_restored_when_the_body_raises(self):
        from opentelemetry import trace

        tracer, _ = _private_tracer()
        before = trace.get_current_span()

        with pytest.raises(_Boom):
            with tracer.span("op"):
                _raise_boom()

        assert trace.get_current_span() is before

    def test_an_explicit_parent_context_is_honoured(self):
        from opentelemetry import baggage
        from opentelemetry import context as otel_context
        from opentelemetry import trace

        from xcore.kernel.observability.tracing import (
            extract_trace_context,
            inject_trace_context,
        )

        tracer, exporter = _private_tracer()
        carrier: dict[str, str] = {}
        with tracer.span("remote"):
            inject_trace_context(carrier)
        parent = extract_trace_context(carrier)

        token = otel_context.attach(baggage.set_baggage("tenant", "acme"))
        try:
            with tracer.span("local", context=parent) as span:
                # Comme `use_span` du SDK : le span devient courant dans le
                # contexte ACTIF, dont il garde les autres valeurs.
                assert baggage.get_baggage("tenant") == "acme"
                assert trace.get_current_span() is span._otel_span
        finally:
            otel_context.detach(token)

        remote, local = exporter.get_finished_spans()
        assert local.parent.span_id == remote.context.span_id
        assert local.context.trace_id == remote.context.trace_id

    def test_identifiers_are_those_of_the_sdk_and_formatted_on_demand(self):
        tracer, exporter = _private_tracer()

        with tracer.span("op") as span:
            assert span._trace_id is None and span._span_id is None
        (exported,) = exporter.get_finished_spans()

        assert span.trace_id == format(exported.context.trace_id, "032x")
        assert span.span_id == format(exported.context.span_id, "016x")
        assert tracer.export()[-1]["trace_id"] == span.trace_id

    def test_nothing_starts_before_the_scope_is_entered(self):
        tracer, exporter = _private_tracer()

        scope = tracer.span("jamais ouvert", plugin="shop")

        assert exporter.get_finished_spans() == ()
        assert scope._span is None

    def test_an_unsampled_span_costs_no_export_but_still_propagates(self):
        """
        Échantillonnage (variables OTel standard, ex. OTEL_TRACES_SAMPLER) : un
        span non retenu n'est ni enregistré ni exporté, mais son contexte doit
        continuer de porter la décision aux services appelés.
        """
        from opentelemetry.sdk.trace.sampling import ALWAYS_OFF

        from xcore.kernel.observability.tracing import inject_trace_context

        tracer, exporter = _private_tracer(sampler=ALWAYS_OFF)
        carrier: dict[str, str] = {}

        with pytest.raises(_Boom):
            with tracer.span("op", plugin="shop") as span:
                span.set_attribute("n", 1)
                inject_trace_context(carrier)
                _raise_boom()

        assert exporter.get_finished_spans() == ()
        flags = int(carrier["traceparent"].rsplit("-", 1)[1], 16)
        assert flags & 0x01 == 0, "décision « non retenu » propagée"
        assert carrier["traceparent"].split("-")[1] == span.trace_id
        assert span.status == "error", "le span local garde son état"

    def test_a_span_refused_at_creation_is_still_opened(self, monkeypatch):
        """Un attribut que le SDK refuserait à l'ouverture ne coûte pas le span."""
        tracer, exporter = _private_tracer()
        real = tracer._otel_tracer.start_span
        calls = []

        def picky(name, context=None, attributes=None, **kwargs):
            calls.append(attributes)
            if attributes:
                raise TypeError("attribut refusé")
            return real(name, context=context, **kwargs)

        monkeypatch.setattr(tracer._otel_tracer, "start_span", picky)

        with tracer.span("op", plugin="shop"):
            pass

        (exported,) = exporter.get_finished_spans()
        assert calls == [{"plugin": "shop"}, None]
        assert dict(exported.attributes) == {"plugin": "shop"}
