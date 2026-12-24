"""Canal IPC sandbox multiplexé.

Avant : un verrou sérialisait tout le canal. Sous concurrence la latence
croissait linéairement, et la sonde de santé attendait derrière l'appel en
cours — un appel de plus de `health_check.timeout_seconds` qui croisait la sonde
la faisait expirer et le worker était recyclé en plein appel (reproduit : un
appel non bloquant de 4 s échouait en `all_retries_failed` au bout de 3 s).
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from xcore.kernel.sandbox import worker
from xcore.kernel.sandbox.ipc import (
    MAX_STRAY_LINES,
    STREAM_READER_LIMIT,
    IPCChannel,
    IPCError,
    IPCProcessDead,
    IPCTimeoutError,
    _as_concurrency,
)
from xcore.kernel.sandbox.process_manager import SandboxProcessManager
from xcore.kernel.security.validation import ManifestValidator

WORKER = Path(worker.__file__)


# ── Doublure : un process dont le test pilote les réponses ──────────────────


class _ScriptedProcess:
    """Capture les requêtes écrites ; le test décide quoi répondre et quand."""

    def __init__(self) -> None:
        self.returncode = None
        self.requests: list[dict] = []
        self._lines: asyncio.Queue[bytes] = asyncio.Queue()
        self.stdin = MagicMock()
        self.stdin.write = self._write
        self.stdin.drain = self._noop
        self.stdin.wait_closed = self._noop
        self.stdout = MagicMock()
        self.stdout.readline = self._lines.get

    def _write(self, data: bytes) -> None:
        self.requests.append(json.loads(data.decode()))

    async def _noop(self) -> None:
        return None

    def answer(self, index: int, **fields) -> None:
        """Répond à la requête n° `index`, avec son ipc_id et son jeton."""
        req = self.requests[index]
        line = {
            "status": "ok",
            **fields,
            "ipc_id": req["ipc_id"],
            "ipc_token": req["ipc_token"],
        }
        self._lines.put_nowait((json.dumps(line) + "\n").encode())

    def emit(self, raw: bytes) -> None:
        self._lines.put_nowait(raw)


async def _settle() -> None:
    """Laisse tourner les tâches en attente."""
    for _ in range(5):
        await asyncio.sleep(0)


# ── Canal : démultiplexage ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "value, expected",
    [(1, 1), (8, 8), (0, 1), (-3, 1), (None, 1), ("4", 1), (True, 1), (2.0, 1)],
)
def test_concurrency_is_sanitised(value, expected):
    assert _as_concurrency(value) == expected


def test_a_mock_manifest_value_falls_back_to_serial():
    """Un manifeste de test (MagicMock) ne doit pas casser le sémaphore."""
    assert _as_concurrency(MagicMock()) == 1


async def test_out_of_order_responses_reach_their_own_caller():
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5, max_concurrency=3)

    calls = [asyncio.create_task(channel.call("work", {"n": n})) for n in range(3)]
    await _settle()
    assert len(proc.requests) == 3, "les trois requêtes sont en cours à la fois"

    for index in (2, 0, 1):  # le worker répond dans un autre ordre
        proc.answer(index, echo=proc.requests[index]["payload"]["n"])

    results = await asyncio.gather(*calls)
    assert [r.data["echo"] for r in results] == [0, 1, 2]


async def test_default_is_strictly_serial():
    """Sans `max_concurrency`, la requête suivante attend la réponse précédente."""
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5)

    first = asyncio.create_task(channel.call("work", {"n": 1}))
    second = asyncio.create_task(channel.call("work", {"n": 2}))
    await _settle()
    assert len(proc.requests) == 1, "la seconde n'est pas encore écrite"

    proc.answer(0)
    await first
    await _settle()
    assert len(proc.requests) == 2

    proc.answer(1)
    await second


async def test_concurrency_limit_is_enforced():
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5, max_concurrency=2)

    calls = [asyncio.create_task(channel.call("work", {})) for _ in range(5)]
    await _settle()
    assert len(proc.requests) == 2

    proc.answer(0)
    await _settle()
    assert len(proc.requests) == 3

    for index in range(1, 5):
        await _settle()
        proc.answer(index)
    await asyncio.gather(*calls)


async def test_ping_is_not_queued_behind_a_running_call():
    """La sonde de santé mesure si le worker répond, pas si le plugin est occupé."""
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5)  # série : un seul handler à la fois

    long_call = asyncio.create_task(channel.call("slow", {}))
    await _settle()

    ping = asyncio.create_task(channel.call("ping", {}))
    await _settle()
    assert [r["action"] for r in proc.requests] == ["slow", "ping"]

    proc.answer(1, pong=True)
    assert (await asyncio.wait_for(ping, timeout=1)).data["pong"] is True
    assert not long_call.done()

    proc.answer(0)
    await long_call


# ── Canal : pannes ──────────────────────────────────────────────────────────


async def test_a_timeout_fails_only_its_own_request():
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=0.15, max_concurrency=2)

    lost = asyncio.create_task(channel.call("lost", {}))
    await _settle()
    await asyncio.sleep(0.1)
    kept = asyncio.create_task(channel.call("kept", {}))
    await _settle()

    with pytest.raises(IPCTimeoutError):
        await lost

    proc.answer(1, value="ok")
    assert (await kept).data["value"] == "ok"


async def test_a_late_response_is_ignored_and_not_counted_as_stray():
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=0.05, max_concurrency=2)

    with pytest.raises(IPCTimeoutError):
        await channel.call("slow", {})

    channel._timeout = 5
    next_call = asyncio.create_task(channel.call("next", {}))
    await _settle()
    proc.answer(0, value="too late")  # réponse authentique, plus attendue
    proc.answer(1, value="mine")

    assert (await next_call).data["value"] == "mine"
    assert channel._stray == 0


async def test_eof_fails_every_pending_request():
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5, max_concurrency=3)

    calls = [asyncio.create_task(channel.call("work", {})) for _ in range(3)]
    await _settle()
    proc.emit(b"")  # le worker est mort

    for call in calls:
        with pytest.raises(IPCProcessDead, match="EOF"):
            await call


async def test_a_forged_line_cannot_resolve_a_pending_request():
    """Bon ipc_id mais mauvais jeton : la ligne ne vaut rien."""
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5, max_concurrency=2)

    call = asyncio.create_task(channel.call("work", {}))
    await _settle()
    forged = {
        "status": "ok",
        "value": "FORGED",
        "ipc_id": proc.requests[0]["ipc_id"],
        "ipc_token": "not-the-token",
    }
    proc.emit((json.dumps(forged) + "\n").encode())
    await _settle()
    assert not call.done()

    proc.answer(0, value="real")
    assert (await call).data["value"] == "real"


async def test_a_flood_of_stray_lines_fails_the_pending_requests():
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5, max_concurrency=2)

    calls = [asyncio.create_task(channel.call("work", {})) for _ in range(2)]
    await _settle()
    for _ in range(MAX_STRAY_LINES):
        proc.emit(b"junk\n")

    for call in calls:
        with pytest.raises(IPCError, match="parasites"):
            await call


async def test_close_fails_pending_requests():
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5, max_concurrency=2)

    first = asyncio.create_task(channel.call("work", {}))
    second = asyncio.create_task(channel.call("work", {}))
    await _settle()
    await channel.close()

    # Celle qui attendait sa réponse échoue tout de suite…
    with pytest.raises(IPCProcessDead):
        await asyncio.wait_for(second, timeout=1)
    # …celle qui lisait le pipe échoue dès que le process fermé rend la main.
    proc.emit(b"")
    with pytest.raises(IPCProcessDead):
        await asyncio.wait_for(first, timeout=1)
    assert channel._pending == {}


async def test_a_lone_call_reads_its_own_response_without_any_task():
    """
    Chemin d'un plugin série : pas de tâche lectrice, un seul réveil par
    réponse. Une tâche par appel coûtait ~20 % de latence (mesuré).
    """
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5)

    for index in range(3):
        call = asyncio.create_task(channel.call("work", {}))
        await _settle()
        proc.answer(index)
        await call

    assert channel._reader is None
    assert channel._reading is False


async def test_reading_is_handed_over_when_the_reading_call_finishes_first():
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5, max_concurrency=3)

    calls = [asyncio.create_task(channel.call("work", {"n": n})) for n in range(3)]
    await _settle()

    proc.answer(0)  # la requête qui lisait aboutit ; deux autres attendent
    await calls[0]
    assert channel._reading is True, "une tâche lectrice a pris le relais"
    assert channel._reader is not None and not channel._reader.done()

    proc.answer(2)
    proc.answer(1)
    await asyncio.gather(calls[1], calls[2])
    await _settle()
    assert channel._reading is False, "plus rien à lire : la tâche s'est arrêtée"


async def test_nobody_reads_between_calls():
    """À la demande : hors de tout appel, personne ne lit le pipe."""
    proc = _ScriptedProcess()
    channel = IPCChannel(proc, timeout=5, max_concurrency=2)

    calls = [asyncio.create_task(channel.call("work", {})) for _ in range(2)]
    await _settle()
    proc.answer(0)
    proc.answer(1)
    await asyncio.gather(*calls)
    await _settle()

    assert channel._reading is False
    assert channel._reader is None or channel._reader.done()


# ── Bout en bout : vrai worker ──────────────────────────────────────────────


PLUGIN = """
import asyncio

class Plugin:
    running = 0
    peak = 0

    async def handle(self, action, payload):
        if action == "sleep":
            Plugin.running += 1
            Plugin.peak = max(Plugin.peak, Plugin.running)
            try:
                await asyncio.sleep(payload["s"])
            finally:
                Plugin.running -= 1
            return {"status": "ok", "n": payload.get("n")}
        if action == "peak":
            return {"status": "ok", "peak": Plugin.peak}
        return {"status": "ok"}
"""


def _make_plugin(tmp_path: Path, extra_yaml: str = "") -> Path:
    plugin_dir = tmp_path / "mux_plugin"
    (plugin_dir / "src").mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(
        "name: mux_plugin\nversion: 1.0.0\nexecution_mode: sandboxed\n"
        'permissions:\n  - resource: "*"\n    actions: ["*"]\n    effect: allow\n'
        + extra_yaml
    )
    (plugin_dir / "src" / "main.py").write_text(PLUGIN)
    return plugin_dir


async def _spawn(plugin_dir: Path, max_concurrency: int) -> tuple:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(WORKER),
        str(plugin_dir),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=str(plugin_dir),
        limit=STREAM_READER_LIMIT,
    )
    return proc, IPCChannel(proc, timeout=20, max_concurrency=max_concurrency)


async def test_worker_runs_handlers_concurrently_when_allowed(tmp_path):
    proc, channel = await _spawn(_make_plugin(tmp_path), max_concurrency=10)
    try:
        await channel.call("ping", {})
        started = time.perf_counter()

        results = await asyncio.gather(
            *[channel.call("sleep", {"s": 0.4, "n": n}) for n in range(10)]
        )

        elapsed = time.perf_counter() - started
        assert [r.data["n"] for r in results] == list(range(10))
        assert elapsed < 2.0, f"10 x 0,4 s de front : {elapsed:.2f}s (série = 4 s)"
        assert (await channel.call("peak", {})).data["peak"] == 10
    finally:
        proc.kill()
        await proc.wait()


async def test_worker_stays_serial_by_default(tmp_path):
    """`handle()` n'est jamais réentrant tant que le plugin ne le demande pas."""
    proc, channel = await _spawn(_make_plugin(tmp_path), max_concurrency=1)
    try:
        await asyncio.gather(
            *[channel.call("sleep", {"s": 0.05, "n": n}) for n in range(6)]
        )

        assert (await channel.call("peak", {})).data["peak"] == 1
    finally:
        proc.kill()
        await proc.wait()


async def test_worker_answers_ping_during_a_long_handler(tmp_path):
    proc, channel = await _spawn(_make_plugin(tmp_path), max_concurrency=1)
    try:
        await channel.call("ping", {})
        long_call = asyncio.create_task(channel.call("sleep", {"s": 1.5}))
        await asyncio.sleep(0.2)

        started = time.perf_counter()
        pong = await asyncio.wait_for(channel.call("ping", {}), timeout=1.0)

        assert pong.success
        assert time.perf_counter() - started < 0.5
        assert not long_call.done()
        assert (await long_call).success
    finally:
        proc.kill()
        await proc.wait()


async def test_shutdown_waits_for_handlers_in_flight(tmp_path):
    proc, channel = await _spawn(_make_plugin(tmp_path), max_concurrency=2)
    try:
        await channel.call("ping", {})
        in_flight = asyncio.create_task(channel.call("sleep", {"s": 0.5, "n": 7}))
        await asyncio.sleep(0.1)

        await channel.call("shutdown", {})

        assert in_flight.done(), "la réponse du handler précède celle du shutdown"
        assert in_flight.result().data["n"] == 7
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


# ── Bout en bout : la sonde de santé ne tue plus un appel long ──────────────


async def test_health_check_does_not_recycle_a_worker_busy_with_a_long_call(
    tmp_path,
):
    """
    Sonde toutes les secondes, délai d'une seconde, appel de 2,5 s non bloquant.
    Avant : la sonde expirait derrière l'appel, le worker était recyclé et
    l'appel échouait.
    """
    plugin_dir = _make_plugin(
        tmp_path,
        "resources:\n  timeout_seconds: 30\n"
        "runtime:\n  health_check:\n    enabled: true\n"
        "    interval_seconds: 1\n    timeout_seconds: 1\n",
    )
    manifest, _, _ = ManifestValidator().load_and_validate(plugin_dir)
    mgr = SandboxProcessManager(manifest=manifest, ctx=MagicMock())
    await mgr.start()
    try:
        pid = mgr._process.pid

        result = await mgr.call("sleep", {"s": 2.5, "n": 1})

        assert result["status"] == "ok"
        assert mgr._process.pid == pid, "le worker ne doit pas avoir été recyclé"
        assert mgr._restarts == 0
    finally:
        await mgr.stop()
