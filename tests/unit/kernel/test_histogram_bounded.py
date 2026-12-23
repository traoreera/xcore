"""Le registre de métriques en mémoire ne doit pas grossir avec le nombre d'appels.

Avant : `Histogram.observe()` ajoutait chaque valeur à une liste jamais purgée.
`plugin_latency_seconds` reçoit une observation par appel de plugin : le registre
par défaut gardait donc un flottant par appel, pour toujours (mesuré : 200 000
appels, 200 000 observations retenues), et `sum`/`mean` reparcouraient la liste.
"""

from __future__ import annotations

import random
import sys

from xcore.kernel.observability.metrics import Histogram, MetricsRegistry
from xcore.kernel.permissions.engine import PermissionEngine


def _deep_size(h: Histogram) -> int:
    return sum(sys.getsizeof(v) for v in vars(h).values())


class TestHistogramIsBounded:
    def test_memory_does_not_grow_with_observations(self):
        h = Histogram(name="latency")
        for _ in range(100):
            h.observe(0.001)
        small = _deep_size(h)

        for _ in range(200_000):
            h.observe(0.001)

        assert _deep_size(h) == small
        assert not any(
            isinstance(v, (list, dict)) and len(v) > 16 for v in vars(h).values()
        )

    def test_count_sum_and_mean_match_the_list_they_replace(self):
        rng = random.Random(1234)
        values = [rng.uniform(1e-6, 30.0) for _ in range(20_000)]
        h = Histogram(name="latency")
        for v in values:
            h.observe(v)

        assert h.count == len(values)
        assert h.sum == sum(values)  # même sommation compensée que `sum()`
        assert h.mean == sum(values) / len(values)

    def test_sum_stays_exact_where_a_naive_running_sum_drifts(self):
        h = Histogram(name="latency")
        for v in (0.1, 0.2, 0.3):
            h.observe(v)

        assert h.sum == sum([0.1, 0.2, 0.3]) == 0.6
        assert 0.1 + 0.2 + 0.3 != 0.6  # ce qu'une somme naïve aurait rendu

    def test_integers_and_mixed_magnitudes(self):
        values = [1, 2, 1e16, 1.0, -1e16, 3]
        h = Histogram(name="x")
        for v in values:
            h.observe(v)

        assert h.count == 6
        assert h.sum == sum(float(v) for v in values)

    def test_registry_snapshot_is_unchanged(self):
        reg = MetricsRegistry()
        reg.histogram("latency").observe(0.5)
        reg.histogram("latency").observe(1.5)

        assert reg.snapshot()["histograms"]["latency"] == {
            "count": 2,
            "sum": 2.0,
            "mean": 1.0,
        }


class TestPermissionAuditOnCacheHit:
    """
    Avec `audit_cache_hits=False`, l'entrée d'audit d'un succès de cache n'est
    plus construite pour être jetée. Ce qui est journalisé ne change pas.
    """

    def _engine(self, **kwargs) -> PermissionEngine:
        engine = PermissionEngine(**kwargs)
        engine.load_from_manifest(
            "p", [{"resource": "ok.*", "actions": ["*"], "effect": "allow"}]
        )
        return engine

    def test_every_check_is_logged_by_default(self):
        engine = self._engine()
        for _ in range(5):
            engine.check("p", "ok.read", "execute")

        entries = engine.audit_log(limit=1000)
        assert len(entries) == 5
        assert entries[0] == {
            "plugin": "p",
            "resource": "ok.read",
            "action": "execute",
            "effect": "allow",
        }

    def test_only_the_cache_miss_is_logged_when_cache_hits_are_not_audited(self):
        engine = self._engine(audit_cache_hits=False)
        for _ in range(50):
            engine.check("p", "ok.read", "execute")

        assert len(engine.audit_log(limit=1000)) == 1

    def test_a_denied_cache_hit_still_raises(self):
        from xcore.kernel.permissions.engine import PermissionDenied

        engine = self._engine()
        for _ in range(3):
            try:
                engine.check("p", "forbidden", "execute")
            except PermissionDenied:
                continue
            raise AssertionError("un refus en cache doit toujours lever")

    def test_events_are_emitted_on_a_cache_miss_only(self):
        seen = []

        class _Events:
            def emit_sync(self, name, data):
                seen.append((name, data))

        engine = self._engine(events=_Events())
        for _ in range(4):
            engine.check("p", "ok.read", "execute")

        assert seen == [
            (
                "permission.allow",
                {
                    "plugin": "p",
                    "resource": "ok.read",
                    "action": "execute",
                    "effect": "allow",
                },
            )
        ]
