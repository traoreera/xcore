"""
tracing.py — Interface de tracing.

Noop en mémoire par défaut (aucune configuration requise). Bascule vers un
TracerProvider OpenTelemetry réel quand `TracingConfig.enabled=True` et
`backend="opentelemetry"` : chaque span devient aussi un span OTel exporté
(console si pas d'`endpoint`, OTLP/HTTP sinon), avec trace_id/span_id réels
et propagation W3C TraceContext utilisable à travers process/HTTP.
"""

from __future__ import annotations

import random
import time
from collections import deque
from typing import TYPE_CHECKING, Any, ContextManager, Mapping, MutableMapping

from opentelemetry import context as _otel_context
from opentelemetry import trace as otel_trace
from opentelemetry.propagate import extract as _otel_extract
from opentelemetry.propagate import inject as _otel_inject
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
)
from opentelemetry.trace import Status, StatusCode

from .logging import get_logger

if TYPE_CHECKING:
    from ...configurations.sections import TracingConfig

logger = get_logger("xcore.observability.tracing")

# Un seul TracerProvider global par process (recommandation OTel — les appels
# répétés à set_tracer_provider() au-delà du premier sont ignorés par le SDK).
_provider_configured = False


DEFAULT_MAX_LOCAL_SPANS = 1000


def _max_local_spans(config: "TracingConfig | None") -> int:
    """La taille de l'historique local, prise dans la configuration et bornée à zéro : un réglage
    négatif ou aberrant ne doit pas rendre `deque(maxlen=…)` illimité (`maxlen=None`).
    """
    value = getattr(config, "max_local_spans", DEFAULT_MAX_LOCAL_SPANS)
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_MAX_LOCAL_SPANS
    return max(value, 0)


_monotonic = time.monotonic


class Span:
    """
    Span de tracing.

    Enveloppe optionnellement un span OpenTelemetry réel (`_otel_span`) pour
    bénéficier de l'export SDK, sans changer l'API utilisée par les plugins
    et middlewares (`set_attribute`, `set_status`, `end`, `duration_ms`).

    Un span est créé à CHAQUE appel de plugin, tracing activé ou non : c'est
    pourquoi cette classe est écrite à la main plutôt qu'en dataclass.
      - `__slots__` et un `__init__` direct, sans fabriques par défaut ;
      - `trace_id` / `span_id` ne sont tirés qu'à la première lecture. Sans
        OpenTelemetry ils ne servent qu'à `Tracer.export()`, que presque aucun
        span ne voit jamais passer — les calculer d'avance coûtait deux tirages
        et deux formatages par appel ;
      - le span est son propre gestionnaire de contexte (`with tracer.span(…)`),
        au lieu d'un générateur `@contextmanager` et de son enveloppe.
    Constructeur, attributs et méthodes sont ceux de l'ancienne dataclass.
    """

    __slots__ = (
        "name",
        "_trace_id",
        "_span_id",
        "start_time",
        "end_time",
        "attributes",
        "status",
        "_otel_span",
        "_sink",
    )

    def __init__(
        self,
        name: str,
        trace_id: str | None = None,
        span_id: str | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        attributes: dict[str, Any] | None = None,
        status: str = "ok",
        _otel_span: Any = None,
    ) -> None:
        self.name = name
        self._trace_id = trace_id
        self._span_id = span_id
        self.start_time = _monotonic() if start_time is None else start_time
        self.end_time = end_time
        self.attributes = {} if attributes is None else attributes
        self.status = status
        self._otel_span = _otel_span
        # Historique local du Tracer qui a créé ce span (None hors `Tracer.span`).
        self._sink: deque[Span] | None = None

    @property
    def trace_id(self) -> str:
        value = self._trace_id
        if value is None:
            otel = self._otel_span
            value = self._trace_id = (
                _local_id(128)
                if otel is None
                else format(otel.get_span_context().trace_id, "032x")
            )
        return value

    @trace_id.setter
    def trace_id(self, value: str) -> None:
        self._trace_id = value

    @property
    def span_id(self) -> str:
        value = self._span_id
        if value is None:
            otel = self._otel_span
            value = self._span_id = (
                _local_id(64)
                if otel is None
                else format(otel.get_span_context().span_id, "016x")
            )
        return value

    @span_id.setter
    def span_id(self, value: str) -> None:
        self._span_id = value

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value
        if self._otel_span is not None:
            try:
                self._otel_span.set_attribute(key, value)
            except Exception:
                logger.debug("otel set_attribute failed", key=key)

    def set_status(self, status: str) -> None:
        self.status = status
        if self._otel_span is not None:
            self._otel_span.set_status(
                Status(StatusCode.ERROR if status == "error" else StatusCode.OK)
            )

    def end(self) -> None:
        self.end_time = _monotonic()

    @property
    def duration_ms(self) -> float | None:
        if self.end_time is None:
            return None
        return (self.end_time - self.start_time) * 1000

    # ── Gestionnaire de contexte (span local, sans OpenTelemetry) ────────────

    def __enter__(self) -> "Span":
        self.start_time = _monotonic()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        # Seule une `Exception` marque le span en erreur ; une annulation
        # (`CancelledError`) le termine sans le marquer — comme avant.
        if exc is not None and isinstance(exc, Exception):
            self.set_status("error")
            self.set_attribute("error.message", str(exc))
        self.end_time = _monotonic()
        sink = self._sink
        if sink is not None:
            sink.append(self)
        return False

    # ── Ce que la dataclass fournissait ──────────────────────────────────────

    def _fields(self) -> tuple:
        return (
            self.name,
            self.trace_id,
            self.span_id,
            self.start_time,
            self.end_time,
            self.attributes,
            self.status,
        )

    def __eq__(self, other: object) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return self._fields() == other._fields()  # type: ignore[attr-defined]

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return (
            f"Span(name={self.name!r}, trace_id={self.trace_id!r}, "
            f"span_id={self.span_id!r}, start_time={self.start_time!r}, "
            f"end_time={self.end_time!r}, attributes={self.attributes!r}, "
            f"status={self.status!r})"
        )


class _OtelSpanScope:
    """
    Gestionnaire de contexte d'un span doublé d'un span OpenTelemetry réel.

    Rien n'est démarré avant `__enter__` : créer le gestionnaire sans y entrer
    ne doit pas ouvrir de span OTel ni le rendre courant.

    Le span OTel est ouvert par `start_span` puis rendu courant à la main, au
    lieu de `start_as_current_span` : même span, même contexte, même traitement
    d'une exception (`use_span` du SDK, reproduit dans `__exit__`), sans le
    gestionnaire de contexte à générateur que le SDK crée à chaque appel. Les
    attributs connus à l'ouverture lui sont passés d'un coup — un
    `set_attribute` par attribut prenait le verrou du span à chaque fois — et
    les identifiants ne sont formatés que si quelqu'un les lit.
    """

    __slots__ = ("_tracer", "_name", "_context", "_attrs", "_span", "_token")

    def __init__(self, tracer: "Tracer", name: str, context: Any, attrs: dict) -> None:
        self._tracer = tracer
        self._name = name
        self._context = context
        self._attrs = attrs
        self._span: Span | None = None
        self._token: Any = None

    def __enter__(self) -> Span:
        start_span = self._tracer._otel_tracer.start_span
        attrs = self._attrs
        try:
            otel_span = start_span(
                self._name, context=self._context, attributes=attrs or None
            )
        except Exception:
            # Un attribut que le SDK refuse ne doit pas empêcher le span.
            otel_span = start_span(self._name, context=self._context)
            for k, v in attrs.items():
                try:
                    otel_span.set_attribute(k, v)
                except Exception:
                    logger.debug("otel set_attribute failed", key=k)
        # Comme `use_span` : le span devient courant DANS le contexte actif,
        # même quand son parent a été donné explicitement.
        self._token = _otel_context.attach(otel_trace.set_span_in_context(otel_span))
        span = Span(self._name, attributes=attrs, _otel_span=otel_span)
        self._span = span
        return span

    def __exit__(self, exc_type, exc, tb) -> bool:
        span = self._span
        otel_span = span._otel_span
        failed = exc is not None and isinstance(exc, Exception)
        if failed:
            span.set_status("error")
            span.set_attribute("error.message", str(exc))
        span.end()
        self._tracer._spans.append(span)
        try:
            _otel_context.detach(self._token)
            if failed and otel_span.is_recording():
                # Ce que fait `use_span` du SDK quand une exception le traverse.
                otel_span.record_exception(exc)
                otel_span.set_status(
                    Status(StatusCode.ERROR, f"{type(exc).__name__}: {exc}")
                )
        finally:
            otel_span.end()
        return False


def _local_id(bits: int) -> str:
    """
    Identifiant de span LOCAL (tracing OpenTelemetry désactivé), en hexadécimal.

    `uuid.uuid4()` lit `os.urandom` : deux appels système par appel de plugin,
    pour des identifiants qui ne servent qu'à l'introspection locale
    (`Tracer.export()`) et ne sont ni des secrets ni exportés. Le générateur du
    module `random` suffit et ne quitte pas l'espace utilisateur. Avec un vrai
    tracer OTel, les identifiants viennent du SDK, pas d'ici.
    """
    return format(random.getrandbits(bits), f"0{bits // 4}x")


def _build_otel_tracer(service_name: str, config: "TracingConfig"):
    """Configure (une fois par process) le TracerProvider OTel et retourne un tracer nommé."""
    global _provider_configured
    if not _provider_configured:
        resource = Resource.create({SERVICE_NAME: service_name})
        provider = TracerProvider(resource=resource)

        if endpoint := getattr(config, "endpoint", None):
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )

            exporter = OTLPSpanExporter(endpoint=endpoint)
            exporter_name = "otlp"
            # Batché — évite un appel réseau par span vers le collecteur.
            provider.add_span_processor(BatchSpanProcessor(exporter))
        else:
            exporter = ConsoleSpanExporter()
            exporter_name = "console"
            # Synchrone — export immédiat, indispensable pour voir les spans
            # tout de suite en dev (BatchSpanProcessor attendrait jusqu'à 5s).
            provider.add_span_processor(SimpleSpanProcessor(exporter))
        otel_trace.set_tracer_provider(provider)
        _provider_configured = True
        logger.info(
            "opentelemetry tracer provider configured",
            service_name=service_name,
            exporter=exporter_name,
        )

    return otel_trace.get_tracer(service_name)


class Tracer:
    """
    Tracer facade.

    Sans configuration (ou `backend="noop"`), fonctionne en mémoire pure —
    aucun span n'est exporté, `.export()` renvoie juste l'historique local
    (utile en tests/dev). Avec `backend="opentelemetry"` et `enabled=True`,
    chaque `span()` est aussi un span OTel réel, corrélé via trace_id/span_id
    du SDK et exporté (console ou OTLP selon `endpoint`).
    """

    def __init__(
        self,
        service_name: str = "xcore",
        config: "TracingConfig | None" = None,
    ) -> None:
        self.service_name = service_name
        # BORNÉ : `span()` est traversé par chaque appel de plugin (TracingMiddleware enveloppe
        # tout, même tracing désactivé). Une liste sans limite gardait donc un Span par appel
        # pour toujours — une fuite mesurée à ~562 octets par appel (#305). Un deque garde les
        # N plus récents, ce qui est tout ce que `export()` sert à montrer.
        self._spans: deque[Span] = deque(maxlen=_max_local_spans(config))
        self._otel_tracer = None

        if (
            bool(getattr(config, "enabled", False))
            and getattr(config, "backend", "noop") == "opentelemetry"
        ):
            self._otel_tracer = _build_otel_tracer(service_name, config)

    def shutdown(self) -> None:
        """
        Flush et arrête le TracerProvider OTel (BatchSpanProcessor notamment)
        — à appeler explicitement à l'arrêt de l'app, sinon les spans encore
        dans le buffer batch au moment du shutdown sont perdus, jamais exportés.
        No-op si le backend n'est pas OpenTelemetry.
        """
        if self._otel_tracer is None:
            return
        try:
            otel_trace.get_tracer_provider().shutdown()
        except Exception:
            logger.debug("otel tracer provider shutdown failed", exc_info=True)

    def span(
        self, name: str, *, context: Any = None, **attrs
    ) -> "ContextManager[Span]":
        """
        Crée un span, à utiliser avec `with` : `with tracer.span("op") as span:`.

        `context` : contexte OTel parent explicite (ex. extrait d'un hop IPC
        ou d'un header HTTP via `extract_trace_context`). Sans lui, le span
        est enfant du contexte actif du process courant (comportement OTel
        standard — utile pour la corrélation intra-process automatique).
        """
        if self._otel_tracer is not None:
            return _OtelSpanScope(self, name, context, attrs)
        # Sans OpenTelemetry : le span est son propre gestionnaire de contexte,
        # rangé dans l'historique local à la sortie du `with`.
        span = Span(name, None, None, 0.0, None, attrs)
        span._sink = self._spans
        return span

    def export(self) -> list[dict]:
        """Export local spans (introspection/debug — pas le pipeline d'export OTel)."""
        return [
            {
                "name": s.name,
                "trace_id": s.trace_id,
                "span_id": s.span_id,
                "duration_ms": s.duration_ms,
                "status": s.status,
                "attributes": s.attributes,
            }
            for s in self._spans
        ]


def noop_tracer() -> Tracer:
    """Return a noop tracer."""
    return Tracer("noop")


def inject_trace_context(carrier: MutableMapping[str, str]) -> None:
    """
    Injecte le contexte de trace courant (W3C traceparent) dans `carrier`.

    Contexte vide — ni span ni baggage — : rien à injecter, et on ne traverse
    pas les propagateurs pour le constater (~0,9 µs contre ~0,1 µs, à chaque
    appel sandbox). Suppose des propagateurs qui lisent le contexte, ce qui est
    le cas de tous ceux d'OpenTelemetry.
    """
    if not _otel_context.get_current():
        return
    _otel_inject(carrier)


def extract_trace_context(carrier: Mapping[str, str]) -> Any:
    """Extrait un contexte de trace depuis `carrier` (headers HTTP, enveloppe IPC…)."""
    return _otel_extract(carrier)
