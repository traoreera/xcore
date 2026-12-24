"""Span local bon marché — même contrat qu'avant, sans son coût.

Un span est créé à chaque appel de plugin, tracing activé ou non. Avant : une
dataclass à fabriques par défaut, deux identifiants tirés d'avance et un
générateur `@contextmanager` — 2,5 µs par appel. Mesuré après : 0,4 µs.
"""

from __future__ import annotations

import asyncio

import pytest
from opentelemetry import trace as otel_trace

from xcore.configurations.sections import TracingConfig
from xcore.kernel.observability.tracing import Span, Tracer


def _otel_tracer() -> Tracer:
    return Tracer("svc-test", TracingConfig(enabled=True, backend="opentelemetry"))


# ── Constructeur et attributs : ceux de l'ancienne dataclass ────────────────


class TestSpanContract:
    def test_name_only(self):
        s = Span(name="op")
        assert s.name == "op"
        assert s.status == "ok"
        assert s.attributes == {}
        assert s.end_time is None
        assert s.duration_ms is None
        assert s.start_time > 0

    def test_all_fields_positionally_in_the_dataclass_order(self):
        s = Span("op", "t" * 32, "s" * 16, 1.0, 3.0, {"k": "v"}, "error", "otel")
        assert (s.trace_id, s.span_id) == ("t" * 32, "s" * 16)
        assert s.duration_ms == 2000.0
        assert s.attributes == {"k": "v"}
        assert s.status == "error"
        assert s._otel_span == "otel"

    def test_each_span_gets_its_own_attributes_dict(self):
        a, b = Span("a"), Span("b")
        a.set_attribute("k", 1)
        assert b.attributes == {}

    def test_fields_are_assignable(self):
        s = Span("op")
        s.trace_id = "a" * 32
        s.span_id = "b" * 16
        s.status = "error"
        assert (s.trace_id, s.span_id, s.status) == ("a" * 32, "b" * 16, "error")

    def test_equality_and_repr_cover_the_same_fields(self):
        a = Span("op", "t" * 32, "s" * 16, 1.0, 2.0, {"k": 1})
        b = Span("op", "t" * 32, "s" * 16, 1.0, 2.0, {"k": 1}, _otel_span=object())
        assert a == b  # `_otel_span` ne comptait pas dans la comparaison
        assert a != Span("other", "t" * 32, "s" * 16, 1.0, 2.0, {"k": 1})
        assert a != "op"
        assert "name='op'" in repr(a) and "trace_id=" in repr(a)
        with pytest.raises(TypeError):
            hash(a)  # non hachable, comme la dataclass


# ── Identifiants paresseux ──────────────────────────────────────────────────


class TestLazyIds:
    def test_ids_are_not_drawn_until_read(self):
        s = Span("op")
        assert s._trace_id is None and s._span_id is None

    def test_ids_are_stable_once_read_and_w3c_sized(self):
        s = Span("op")
        first = (s.trace_id, s.span_id)
        assert (s.trace_id, s.span_id) == first
        assert len(first[0]) == 32 and len(first[1]) == 16
        int(first[0], 16), int(first[1], 16)

    def test_export_still_shows_ids(self):
        tracer = Tracer("svc")
        with tracer.span("op"):
            pass
        (exported,) = tracer.export()
        assert len(exported["trace_id"]) == 32 and len(exported["span_id"]) == 16
        assert tracer.export()[0]["trace_id"] == exported["trace_id"]


# ── Gestionnaire de contexte, sans OpenTelemetry ────────────────────────────


class TestLocalSpanScope:
    def test_with_yields_a_span_carrying_the_keyword_attributes(self):
        tracer = Tracer("svc")
        with tracer.span("op", plugin="shop", action="buy") as span:
            assert isinstance(span, Span)
            assert span.attributes == {"plugin": "shop", "action": "buy"}
            assert span.end_time is None

        assert span.duration_ms is not None and span.duration_ms >= 0
        assert span.status == "ok"

    def test_the_span_joins_the_history_only_when_the_block_ends(self):
        tracer = Tracer("svc")
        with tracer.span("op") as span:
            assert list(tracer._spans) == []
        assert list(tracer._spans) == [span]

    def test_creating_a_span_without_entering_it_records_nothing(self):
        tracer = Tracer("svc")
        tracer.span("never-entered")
        assert tracer.export() == []

    def test_the_clock_starts_when_the_block_is_entered(self):
        tracer = Tracer("svc")
        scope = tracer.span("op")
        before = scope.start_time
        with scope as span:
            assert span.start_time > before

    def test_an_exception_marks_the_span_and_propagates(self):
        tracer = Tracer("svc")
        with pytest.raises(ValueError, match="boom"):
            with tracer.span("op") as span:
                raise ValueError("boom")

        assert span.status == "error"
        assert span.attributes["error.message"] == "boom"
        assert span.end_time is not None
        assert list(tracer._spans) == [span]

    def test_a_cancellation_ends_the_span_without_marking_it_as_an_error(self):
        tracer = Tracer("svc")
        with pytest.raises(asyncio.CancelledError):
            with tracer.span("op") as span:
                raise asyncio.CancelledError()

        assert span.status == "ok"
        assert "error.message" not in span.attributes
        assert list(tracer._spans) == [span]

    def test_history_stays_bounded(self):
        tracer = Tracer("svc", TracingConfig(max_local_spans=5))
        for i in range(50):
            with tracer.span(f"op{i}"):
                pass
        assert [s["name"] for s in tracer.export()] == [f"op{i}" for i in range(45, 50)]

    def test_a_bare_span_is_usable_as_a_context_manager(self):
        with Span("op") as span:
            pass
        assert span.end_time is not None


# ── Avec OpenTelemetry ──────────────────────────────────────────────────────


class TestOtelSpanScope:
    def test_nothing_starts_before_the_block_is_entered(self):
        tracer = _otel_tracer()
        current = otel_trace.get_current_span()

        scope = tracer.span("never-entered")

        assert otel_trace.get_current_span() is current
        assert tracer.export() == []
        del scope

    def test_the_otel_span_is_current_inside_the_block_only(self):
        tracer = _otel_tracer()
        outside = otel_trace.get_current_span()

        with tracer.span("op", plugin="shop") as span:
            inside = otel_trace.get_current_span()
            assert inside is span._otel_span
            assert format(inside.get_span_context().trace_id, "032x") == span.trace_id

        assert otel_trace.get_current_span() is outside
        assert span.attributes == {"plugin": "shop"}
        assert list(tracer._spans) == [span]

    def test_an_exception_marks_both_spans_and_propagates(self):
        tracer = _otel_tracer()
        with pytest.raises(ValueError):
            with tracer.span("op") as span:
                raise ValueError("boom")

        assert span.status == "error"
        assert span.attributes["error.message"] == "boom"
        assert span.end_time is not None

    def test_a_cancellation_does_not_mark_the_span_as_an_error(self):
        tracer = _otel_tracer()
        with pytest.raises(asyncio.CancelledError):
            with tracer.span("op") as span:
                raise asyncio.CancelledError()

        assert span.status == "ok"
