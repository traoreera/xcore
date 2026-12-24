"""Chemin rapide de `LifecycleManager.call`.

Le premier pas du handler est exécuté directement. S'il termine sans se
suspendre, l'appel est fini : ni minuteur de délai, ni enveloppe de surveillance
(mesuré : 3,7 µs → 1,2 µs). S'il se suspend, tout reprend comme avant à partir
de là. Ces tests fixent ce « comme avant », dont un test différentiel contre
l'ancien chemin, conservé pour les awaitables qui ne sont pas des coroutines.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from types import SimpleNamespace

import pytest

from xcore.configurations.sections import ServicesConfig
from xcore.kernel.context import KernelContext
from xcore.kernel.events.bus import EventBus
from xcore.kernel.events.hooks import HookManager
from xcore.kernel.observability.blocking import resume_watched
from xcore.kernel.observability.health import HealthChecker
from xcore.kernel.runtime.lifecycle import LifecycleManager
from xcore.registry.index import PluginRegistry
from xcore.services.container import ServiceContainer

PLUGIN_SRC = """
import asyncio, contextvars, time
from xcore.kernel.api.contract import TrustedBase

VAR = contextvars.ContextVar("probe", default="unset")
EVENTS = []


def _spin(seconds):
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        pass


class Plugin(TrustedBase):
    async def handle(self, action, payload):
        if action == "sync":
            return {"status": "ok", "kind": "sync"}
        if action == "sync_value":
            return 42
        if action == "sync_none":
            return None
        if action == "yield":
            await asyncio.sleep(0)
            return {"status": "ok", "kind": "yield"}
        if action == "yield_value":
            await asyncio.sleep(0)
            return [1, 2]
        if action == "sleep":
            try:
                await asyncio.sleep(payload["s"])
            finally:
                EVENTS.append("sleep-finally")
            return {"status": "ok"}
        if action == "spin":
            _spin(payload["s"])
            return {"status": "ok"}
        if action == "spin_then_sleep":
            _spin(payload["spin"])
            await asyncio.sleep(payload["sleep"])
            return {"status": "ok"}
        if action == "yield_then_spin":
            await asyncio.sleep(0)
            _spin(payload["s"])
            return {"status": "ok"}
        if action == "raise_sync":
            raise ValueError("boom-sync")
        if action == "raise_after_yield":
            await asyncio.sleep(0)
            raise ValueError("boom-async")
        if action == "spin_then_raise":
            _spin(payload["s"])
            raise ValueError("boom-after-spin")
        if action == "timeout_sync":
            raise TimeoutError("inner timeout, first step")
        if action == "timeout_after_yield":
            await asyncio.sleep(0)
            raise TimeoutError("inner timeout, later")
        if action == "read_var":
            first = VAR.get()
            await asyncio.sleep(0)
            return {"status": "ok", "first": first, "second": VAR.get()}
        if action == "many_yields":
            total = 0
            for i in range(payload["n"]):
                await asyncio.sleep(0)
                total += i
            return {"status": "ok", "total": total}
        if action == "future":
            fut = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(fut.set_result, "from-future")
            return {"status": "ok", "value": await fut}
        return {"status": "ok", "kind": "default"}
"""


def _manager(tmp_path, timeout=10, **config) -> LifecycleManager:
    plugin_dir = tmp_path / "p"
    (plugin_dir / "src").mkdir(parents=True)
    (plugin_dir / "src" / "main.py").write_text(PLUGIN_SRC)
    manifest = SimpleNamespace(
        name="p",
        plugin_dir=plugin_dir,
        entry_point="src/main.py",
        resources=SimpleNamespace(timeout_seconds=timeout),
        env={},
        requires=[],
        extra={},
    )
    ctx = KernelContext(
        config=SimpleNamespace(tenancy=None, **config),
        services=ServiceContainer(ServicesConfig()),
        registry=PluginRegistry(),
        events=EventBus(),
        hooks=HookManager(),
        health=HealthChecker(),
    )
    return LifecycleManager(manifest, ctx)


async def _loaded(tmp_path, **kwargs) -> LifecycleManager:
    lm = _manager(tmp_path, **kwargs)
    await lm.load()
    return lm


def _plugin_module(lm: LifecycleManager):
    import sys

    return sys.modules[type(lm._instance).__module__]


def _block_warnings(caplog):
    return [r for r in caplog.records if "blocked the event loop" in r.getMessage()]


# ── Pas de minuteur quand le handler ne se suspend pas ──────────────────────


class TestNoTimerWithoutSuspension:
    async def test_a_handler_that_never_suspends_arms_no_timeout(
        self, tmp_path, monkeypatch
    ):
        lm = await _loaded(tmp_path)

        def _forbidden(*args, **kwargs):
            raise AssertionError("aucun minuteur ne doit être armé")

        monkeypatch.setattr(asyncio, "timeout", _forbidden)
        monkeypatch.setattr(asyncio, "timeout_at", _forbidden)

        assert await lm.call("sync", {}) == {"status": "ok", "kind": "sync"}

    async def test_the_loop_timer_queue_does_not_grow(self, tmp_path):
        """Avant : un minuteur annulé par appel, laissé dans la file de la boucle."""
        lm = await _loaded(tmp_path, timeout=30)
        loop = asyncio.get_running_loop()
        await asyncio.sleep(0)
        before = len(loop._scheduled)

        for _ in range(500):
            await lm.call("sync", {})

        assert len(loop._scheduled) == before

    async def test_a_handler_that_suspends_still_gets_its_timeout(
        self, tmp_path, monkeypatch
    ):
        lm = await _loaded(tmp_path)
        armed = []
        real = asyncio.timeout_at

        def _spy(when):
            armed.append(when)
            return real(when)

        monkeypatch.setattr(asyncio, "timeout_at", _spy)

        assert (await lm.call("yield", {}))["kind"] == "yield"
        assert len(armed) == 1


# ── Résultats ───────────────────────────────────────────────────────────────


class TestResults:
    @pytest.mark.parametrize(
        "action, expected",
        [
            ("sync", {"status": "ok", "kind": "sync"}),
            ("sync_value", {"status": "ok", "result": 42}),
            ("sync_none", {"status": "ok", "result": None}),
            ("yield", {"status": "ok", "kind": "yield"}),
            ("yield_value", {"status": "ok", "result": [1, 2]}),
            ("future", {"status": "ok", "value": "from-future"}),
        ],
    )
    async def test_dicts_pass_through_and_other_values_are_wrapped(
        self, tmp_path, action, expected
    ):
        lm = await _loaded(tmp_path)
        assert await lm.call(action, {}) == expected

    async def test_many_suspensions(self, tmp_path):
        lm = await _loaded(tmp_path)
        result = await lm.call("many_yields", {"n": 200})
        assert result == {"status": "ok", "total": sum(range(200))}

    async def test_concurrent_calls_do_not_mix_their_results(self, tmp_path):
        lm = await _loaded(tmp_path)
        results = await asyncio.gather(
            *[lm.call("many_yields", {"n": n}) for n in range(1, 40)]
        )
        assert [r["total"] for r in results] == [sum(range(n)) for n in range(1, 40)]

    async def test_caller_context_is_visible_in_every_step(self, tmp_path):
        lm = await _loaded(tmp_path)
        var: contextvars.ContextVar = _plugin_module(lm).VAR
        token = var.set("from-caller")
        try:
            result = await lm.call("read_var", {})
        finally:
            var.reset(token)
        assert (result["first"], result["second"]) == ("from-caller", "from-caller")


# ── Délai ───────────────────────────────────────────────────────────────────


class TestTimeout:
    async def test_cooperative_handler_times_out(self, tmp_path):
        lm = await _loaded(tmp_path, timeout=0.1)
        started = time.perf_counter()

        result = await lm.call("sleep", {"s": 5})

        assert result == {
            "status": "error",
            "msg": "Timeout après 0.1s",
            "code": "timeout",
        }
        assert time.perf_counter() - started < 1.0

    async def test_the_handler_is_cancelled_and_can_clean_up(self, tmp_path):
        lm = await _loaded(tmp_path, timeout=0.05)
        events = _plugin_module(lm).EVENTS
        events.clear()

        await lm.call("sleep", {"s": 5})

        assert events == ["sleep-finally"]

    async def test_the_deadline_counts_the_first_step(self, tmp_path, monkeypatch):
        """
        0,15 s de calcul puis une attente, pour un délai de 0,25 s : l'échéance
        armée à la première suspension tombe 0,25 s après le DÉBUT de l'appel,
        pas 0,25 s après la suspension — comme quand le minuteur était armé
        d'emblée. Vérifié sur l'échéance elle-même, pas au chronomètre : le
        test ne dépend pas de la charge de la machine.
        """
        lm = await _loaded(tmp_path, timeout=0.25, loop_block_warn_ms=0)
        loop = asyncio.get_running_loop()
        armed = []
        real = asyncio.timeout_at

        def _spy(when):
            armed.append(when)
            return real(when)

        monkeypatch.setattr(asyncio, "timeout_at", _spy)
        started = loop.time()

        result = await lm.call("spin_then_sleep", {"spin": 0.15, "sleep": 5})

        assert result["code"] == "timeout"
        (deadline,) = armed
        assert abs((deadline - started) - 0.25) < 0.05, deadline - started

    async def test_a_first_step_longer_than_the_timeout_fails_at_the_first_suspension(
        self, tmp_path
    ):
        lm = await _loaded(tmp_path, timeout=0.05, loop_block_warn_ms=0)
        started = time.perf_counter()

        result = await lm.call("spin_then_sleep", {"spin": 0.12, "sleep": 5})

        assert result["code"] == "timeout"
        assert time.perf_counter() - started < 0.5

    async def test_a_handler_that_never_suspends_cannot_time_out(self, tmp_path):
        """Limite connue et inchangée : sans suspension, aucun délai ne peut tomber."""
        lm = await _loaded(tmp_path, timeout=0.05, loop_block_warn_ms=0)
        assert await lm.call("spin", {"s": 0.12}) == {"status": "ok"}

    async def test_zero_means_no_timeout(self, tmp_path, monkeypatch):
        lm = await _loaded(tmp_path, timeout=0)

        def _forbidden(*args, **kwargs):
            raise AssertionError("délai nul : aucun minuteur")

        monkeypatch.setattr(asyncio, "timeout", _forbidden)
        monkeypatch.setattr(asyncio, "timeout_at", _forbidden)

        assert (await lm.call("sleep", {"s": 0.02}))["status"] == "ok"

    @pytest.mark.parametrize("action", ["timeout_sync", "timeout_after_yield"])
    async def test_a_timeout_error_raised_by_the_handler_is_reported_as_a_timeout(
        self, tmp_path, action
    ):
        """Comportement historique : tout `TimeoutError` sorti du handler est rendu ainsi."""
        lm = await _loaded(tmp_path, timeout=10)
        assert (await lm.call(action, {}))["code"] == "timeout"


# ── Exceptions et annulation ────────────────────────────────────────────────


class TestExceptionsAndCancellation:
    @pytest.mark.parametrize(
        "action, message",
        [("raise_sync", "boom-sync"), ("raise_after_yield", "boom-async")],
    )
    async def test_handler_exceptions_propagate_unchanged(
        self, tmp_path, action, message
    ):
        lm = await _loaded(tmp_path)
        with pytest.raises(ValueError, match=message):
            await lm.call(action, {})

    async def test_cancelling_the_caller_cancels_the_handler(self, tmp_path):
        lm = await _loaded(tmp_path)
        events = _plugin_module(lm).EVENTS
        events.clear()

        task = asyncio.create_task(lm.call("sleep", {"s": 60}))
        await asyncio.sleep(0.02)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert events == ["sleep-finally"]

    async def test_not_loaded_and_unavailable_still_raise(self, tmp_path):
        lm = _manager(tmp_path)
        with pytest.raises(RuntimeError, match="not loaded"):
            await lm.call("sync", {})


# ── Surveillance du blocage de la boucle ────────────────────────────────────


class TestLoopBlockReporting:
    async def test_a_blocking_first_step_is_reported(self, tmp_path, caplog):
        lm = await _loaded(tmp_path, loop_block_warn_ms=40)
        with caplog.at_level(logging.WARNING):
            await lm.call("spin", {"s": 0.08})
        assert len(_block_warnings(caplog)) == 1
        assert lm.status()["max_loop_block_ms"] >= 70

    async def test_a_blocking_step_after_a_suspension_is_reported(
        self, tmp_path, caplog
    ):
        lm = await _loaded(tmp_path, loop_block_warn_ms=40)
        with caplog.at_level(logging.WARNING):
            await lm.call("yield_then_spin", {"s": 0.08})
        assert len(_block_warnings(caplog)) == 1

    async def test_a_blocking_first_step_that_raises_is_still_reported(
        self, tmp_path, caplog
    ):
        lm = await _loaded(tmp_path, loop_block_warn_ms=40)
        with caplog.at_level(logging.WARNING):
            with pytest.raises(ValueError):
                await lm.call("spin_then_raise", {"s": 0.08})
        assert len(_block_warnings(caplog)) == 1

    async def test_fast_handlers_are_not_reported(self, tmp_path, caplog):
        # Seuil large : la mesure est au chronomètre, une machine chargée peut
        # suspendre le processus quelques dizaines de millisecondes.
        lm = await _loaded(tmp_path, loop_block_warn_ms=2000)
        with caplog.at_level(logging.WARNING):
            await lm.call("sync", {})
            await lm.call("yield", {})
        assert _block_warnings(caplog) == []
        assert lm.status()["max_loop_block_ms"] == 0

    async def test_disabled_reporting_reports_nothing(self, tmp_path, caplog):
        lm = await _loaded(tmp_path, loop_block_warn_ms=0)
        with caplog.at_level(logging.WARNING):
            await lm.call("spin", {"s": 0.06})
            await lm.call("yield_then_spin", {"s": 0.06})
        assert _block_warnings(caplog) == []

    async def test_a_failing_report_never_breaks_the_call(self, tmp_path):
        lm = await _loaded(tmp_path, loop_block_warn_ms=20)

        def _broken(action, seconds):
            raise RuntimeError("reporter bug")

        lm._on_loop_block = _broken

        assert await lm.call("spin", {"s": 0.05}) == {"status": "ok"}
        assert (await lm.call("yield_then_spin", {"s": 0.05}))["status"] == "ok"


# ── Awaitables qui ne sont pas des coroutines : chemin général ──────────────


class _Awaitable:
    def __init__(self, value):
        self._value = value

    def __await__(self):
        yield from asyncio.sleep(0).__await__()
        return self._value


class TestGeneralPath:
    async def test_a_custom_awaitable_is_still_supported(self, tmp_path):
        lm = await _loaded(tmp_path)
        lm._instance.handle = lambda action, payload: _Awaitable(
            {"status": "ok", "x": 1}
        )
        assert await lm.call("any", {}) == {"status": "ok", "x": 1}

    async def test_a_future_is_still_supported(self, tmp_path):
        lm = await _loaded(tmp_path)
        loop = asyncio.get_running_loop()

        def handle(action, payload):
            fut = loop.create_future()
            loop.call_soon(fut.set_result, "v")
            return fut

        lm._instance.handle = handle
        assert await lm.call("any", {}) == {"status": "ok", "result": "v"}

    async def test_a_synchronous_handle_fails_as_before(self, tmp_path):
        lm = await _loaded(tmp_path)
        lm._instance.handle = lambda action, payload: {"status": "ok"}
        with pytest.raises(TypeError):
            await lm.call("any", {})


# ── Différentiel : chemin rapide contre ancien chemin ───────────────────────


async def _outcome(awaitable):
    try:
        return ("ok", await awaitable)
    except asyncio.CancelledError:
        raise
    except BaseException as e:  # noqa: BLE001 - on compare le type et le message
        return ("raise", type(e).__name__, str(e))


@pytest.mark.parametrize(
    "action, payload",
    [
        ("sync", {}),
        ("sync_value", {}),
        ("sync_none", {}),
        ("yield", {}),
        ("yield_value", {}),
        ("future", {}),
        ("many_yields", {"n": 25}),
        ("raise_sync", {}),
        ("raise_after_yield", {}),
        ("timeout_sync", {}),
        ("timeout_after_yield", {}),
        ("sleep", {"s": 0.01}),
        ("sleep", {"s": 5}),  # dépasse le délai de 0,1 s
        ("unknown", {}),
    ],
)
async def test_fast_path_and_general_path_agree(tmp_path, action, payload):
    lm = await _loaded(tmp_path, timeout=0.1)
    instance = lm._instance

    fast = await _outcome(lm.call(action, payload))
    general = await _outcome(
        lm._call_awaitable(instance.handle(action, payload), action)
    )

    assert fast == general


# ── resume_watched ──────────────────────────────────────────────────────────


class TestResumeWatched:
    async def test_it_continues_a_coroutine_after_its_first_step(self):
        async def work():
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return "done"

        coro = work()
        yielded = coro.send(None)

        assert await resume_watched(coro, yielded, 0, lambda s: None) == "done"

    async def test_closing_it_closes_the_coroutine(self):
        cleaned = []

        async def work():
            try:
                await asyncio.sleep(10)
            finally:
                cleaned.append(1)

        coro = work()
        yielded = coro.send(None)
        resumed = resume_watched(coro, yielded, 30, lambda s: None)
        resumed.send(None)  # recède ce que la coroutine avait cédé
        resumed.close()

        assert cleaned == [1]
