"""Canal IPC sandbox en LECTURE DIRECTE.

Le canal lit lui-même le stdout du worker (`IPCChannel.attach_reader`, ce que
fait `open_worker_channel`) au lieu de tirer des lignes d'un `StreamReader`.
Mêmes garanties que la lecture tirée — `test_sandbox_ipc_multiplex.py` —, plus
ce que le `StreamReader` faisait à sa place : découpage en lignes, ligne trop
longue, et surtout ne rien lire tant qu'aucune requête n'attend.

Les scénarios pilotés tournent sur les DEUX boucles d'événements : asyncio et
uvloop, qui est celle de production sous uvicorn.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import inspect
import json
import os
import signal
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from xcore.kernel.sandbox import ipc, worker
from xcore.kernel.sandbox.ipc import (
    MAX_STRAY_LINES,
    IPCChannel,
    IPCError,
    IPCProcessDead,
    IPCTimeoutError,
    open_worker_channel,
)
from xcore.kernel.sandbox.process_manager import (
    ProcessState,
    SandboxConfig,
    SandboxProcessManager,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="lecture directe : POSIX uniquement"
)

WORKER = Path(worker.__file__)

# Taille d'une lecture du transport de pipe d'asyncio (uvloop lit moins).
MAX_READ = 256 * 1024


# ── Doublure : un process dont stdout est un vrai pipe ──────────────────────


class _PipedProcess:
    """Capture les requêtes écrites ; le test écrit les réponses dans le pipe."""

    def __init__(self) -> None:
        self.returncode = None
        self.requests: list[dict] = []
        self.stdin = MagicMock()
        self.stdin.write = self._write
        self.stdin.drain = self._noop
        self.stdin.wait_closed = self._noop
        # Octets que le pipe n'a pas pris d'un coup (0 : tout est parti).
        self.unsent = 0
        self.stdin.transport.get_write_buffer_size = lambda: self.unsent
        self.stdout = None  # comme le Process de `open_worker_channel`
        read_fd, self.write_fd = os.pipe()
        os.set_blocking(self.write_fd, False)
        self.read_pipe = os.fdopen(read_fd, "rb", buffering=0)

    def _write(self, data: bytes) -> None:
        self.requests.append(json.loads(data))

    async def _noop(self) -> None:
        return None

    def line(self, index: int, **fields) -> bytes:
        """La réponse à la requête n° `index`, avec son ipc_id et son jeton."""
        req = self.requests[index]
        body = {
            "status": "ok",
            **fields,
            "ipc_id": req["ipc_id"],
            "ipc_token": req["ipc_token"],
        }
        return (json.dumps(body) + "\n").encode()

    def answer(self, index: int, **fields) -> None:
        self.emit(self.line(index, **fields))

    def emit(self, raw: bytes) -> None:
        assert os.write(self.write_fd, raw) == len(raw)

    async def pump(self, raw: bytes) -> None:
        """Écrit plus que la capacité du pipe, pendant que le canal lit."""
        view = memoryview(raw)
        while view:
            with contextlib.suppress(BlockingIOError):
                view = view[os.write(self.write_fd, view[:65536]) :]
            await asyncio.sleep(0)

    def close_stdout(self) -> None:
        """Le worker ferme stdout (ou meurt) : EOF côté canal."""
        if self.write_fd >= 0:
            os.close(self.write_fd)
            self.write_fd = -1


@contextlib.asynccontextmanager
async def _direct(**kwargs):
    proc = _PipedProcess()
    channel = IPCChannel(proc, **kwargs)
    channel.started = []  # tâches lancées par `_start`
    await channel.attach_reader(proc.read_pipe)
    try:
        yield proc, channel
    finally:
        await channel.close()
        proc.close_stdout()
        # Un scénario qui échoue ne laisse pas d'appel en suspens derrière lui.
        for task in channel.started:
            task.cancel()
        await asyncio.gather(*channel.started, return_exceptions=True)


async def _settle() -> None:
    """Laisse tourner la boucle : tâches en attente et lectures du pipe."""
    for _ in range(20):
        await asyncio.sleep(0)


async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition jamais atteinte"
        await asyncio.sleep(0.001)


def _start(channel: IPCChannel, action: str = "work", payload=None) -> asyncio.Task:
    task = asyncio.create_task(channel.call(action, payload or {}))
    channel.started.append(task)
    return task


async def _within(awaitable, seconds: float = 5.0):
    """Borne une attente : un délai qui ne tombe jamais échoue, il ne bloque pas."""
    return await asyncio.wait_for(awaitable, timeout=seconds)


# ── Scénarios : démultiplexage ──────────────────────────────────────────────


async def out_of_order_responses_reach_their_own_caller():
    async with _direct(timeout=5, max_concurrency=3) as (proc, channel):
        calls = [_start(channel, payload={"n": n}) for n in range(3)]
        await _settle()
        assert len(proc.requests) == 3, "les trois requêtes sont en cours à la fois"

        for index in (2, 0, 1):
            proc.answer(index, echo=proc.requests[index]["payload"]["n"])

        results = await asyncio.gather(*calls)
        assert [r.data["echo"] for r in results] == [0, 1, 2]
        assert channel._pending == {} and channel._deadlines == {}


async def default_is_strictly_serial():
    async with _direct(timeout=5) as (proc, channel):
        first, second = _start(channel), _start(channel)
        await _settle()
        assert len(proc.requests) == 1, "la seconde n'est pas encore écrite"

        proc.answer(0)
        await first
        await _settle()
        assert len(proc.requests) == 2
        proc.answer(1)
        await second


async def ping_is_not_queued_behind_a_running_call():
    async with _direct(timeout=5) as (proc, channel):
        long_call = _start(channel, "slow")
        await _settle()
        ping = _start(channel, "ping")
        await _settle()
        assert [r["action"] for r in proc.requests] == ["slow", "ping"]

        proc.answer(1, pong=True)
        assert (await asyncio.wait_for(ping, timeout=2)).data["pong"] is True
        assert not long_call.done()
        proc.answer(0)
        await long_call


async def the_stamps_stay_inside_the_channel():
    """
    `ipc_id` et `ipc_token` servent à reconnaître la réponse ; ils ne font pas
    partie du résultat. Laissés dedans, le jeton du canal partait avec chaque
    résultat d'un plugin sandbox — jusqu'au client HTTP.
    """
    async with _direct(timeout=5) as (proc, channel):
        call = _start(channel)
        await _settle()
        proc.answer(0, value="x", nested={"ipc_token": "donnée du plugin"})

        response = await _within(call)

        assert response.success is True
        assert response.data == {
            "status": "ok",
            "value": "x",
            "nested": {"ipc_token": "donnée du plugin"},
        }


async def request_ids_are_a_counter_per_channel():
    async with _direct(timeout=5, max_concurrency=4) as (proc, channel):
        calls = [_start(channel) for _ in range(4)]
        await _settle()

        assert [r["ipc_id"] for r in proc.requests] == ["1", "2", "3", "4"]
        assert {r["ipc_token"] for r in proc.requests} == {channel._token}
        for index in range(4):
            proc.answer(index)
        await asyncio.gather(*calls)

    async with _direct(timeout=5) as (other_proc, other):
        call = _start(other)
        await _settle()
        # Même identifiant sur un autre canal : ce qui distingue, c'est le jeton.
        assert other_proc.requests[0]["ipc_id"] == "1"
        assert other._token != channel._token
        other_proc.answer(0)
        await call


# ── Scénarios : découpage en lignes ─────────────────────────────────────────


async def a_response_split_across_reads():
    async with _direct(timeout=5) as (proc, channel):
        call = _start(channel)
        await _settle()
        line = proc.line(0, value="entière")

        sent = 0
        for cut in (1, 10, len(line) - 1):  # jusqu'à l'avant-dernier octet
            proc.emit(line[sent:cut])
            sent = cut
            await _settle()
            assert not call.done()
        proc.emit(line[sent:])

        assert (await call).data["value"] == "entière"
        assert channel._partial == b""


async def two_responses_in_one_read():
    async with _direct(timeout=5, max_concurrency=2) as (proc, channel):
        calls = [_start(channel), _start(channel)]
        await _settle()

        proc.emit(proc.line(1, n=1) + proc.line(0, n=0))  # une seule écriture

        assert [r.data["n"] for r in await asyncio.gather(*calls)] == [0, 1]


async def a_response_followed_by_the_start_of_the_next():
    async with _direct(timeout=5, max_concurrency=2) as (proc, channel):
        calls = [_start(channel), _start(channel)]
        await _settle()
        first, second = proc.line(0, n=0), proc.line(1, n=1)

        proc.emit(first + second[:12])  # une réponse entière, le début d'une autre
        assert (await _within(calls[0])).data["n"] == 0
        await _settle()
        assert not calls[1].done()
        assert bytes(channel._partial) == second[:12]

        proc.emit(second[12:])
        assert (await _within(calls[1])).data["n"] == 1
        assert channel._stray == 0


async def a_large_response_arrives_in_many_reads():
    async with _direct(timeout=10) as (proc, channel):
        call = _start(channel)
        await _settle()
        blob = "x" * 400_000  # ~6 fois la capacité du pipe

        await proc.pump(proc.line(0, blob=blob))

        assert (await call).data["blob"] == blob


async def what_follows_the_last_awaited_response_waits_for_the_next_call():
    async with _direct(timeout=5) as (proc, channel):
        call = _start(channel)
        await _settle()

        proc.emit(proc.line(0) + b"junk\n" * 3)  # dans la même lecture
        await call
        await _settle()
        assert channel._stray == 0, "rien n'est interprété hors d'un appel"
        assert bytes(channel._stash) == b"junk\n" * 3
        assert channel._paused is True

        following = _start(channel)
        await _settle()
        assert channel._stray == 3, "compté au compte de l'appel suivant"
        assert channel._paused is False and not channel._stash
        proc.answer(1)
        await following
        assert channel._stray == 0


# ── Scénarios : rien n'est lu hors d'un appel ───────────────────────────────


async def stray_lines_written_between_calls_count_against_the_next_call():
    async with _direct(timeout=5) as (proc, channel):
        for _ in range(MAX_STRAY_LINES - 1):
            proc.emit(b"junk\n")
        await _settle()
        assert channel._stray == 0 and channel._paused is True

        call = _start(channel)
        await _settle()
        assert channel._stray == MAX_STRAY_LINES - 1
        proc.answer(0, value="mine")
        assert (await call).data["value"] == "mine"


async def a_flood_written_between_calls_fails_the_next_call_only():
    async with _direct(timeout=5) as (proc, channel):
        for _ in range(MAX_STRAY_LINES):
            proc.emit(b"junk\n")
        await _settle()

        with pytest.raises(IPCError, match="parasites"):
            await asyncio.wait_for(channel.call("work", {}), timeout=2)

        following = _start(channel)
        await _settle()
        proc.answer(1, value="ok")
        assert (await following).data["value"] == "ok"


async def reading_stops_while_no_call_is_waiting():
    """
    Un plugin qui écrit sans fin sur fd 1 hors de tout appel ne coûte au kernel
    qu'UNE lecture : ensuite le pipe se remplit et c'est le plugin qui bloque.
    """
    async with _direct(timeout=5) as (proc, channel):
        written = 0
        for _ in range(64):  # jusqu'à 4 Mio si le canal lisait sans limite
            try:
                written += os.write(proc.write_fd, b"x" * 65536)
            except BlockingIOError:
                break  # pipe plein : l'écrivain est bloqué
            await _settle()
        else:
            pytest.fail("le pipe ne se remplit jamais : le canal lit sans limite")

        assert 0 < len(channel._stash) <= MAX_READ
        assert channel._paused is True
        assert channel._partial == b"", "rien n'est interprété"


# ── Scénarios : lignes illégales ────────────────────────────────────────────


async def an_overlong_line_fails_the_pending_requests_and_the_channel_survives():
    async with _direct(timeout=5, max_output_size=1024) as (proc, channel):
        assert channel._read_limit == 1024 + 4096
        call = _start(channel)
        await _settle()

        proc.emit(b"x" * 6000)  # dépasse la limite, pas encore de fin de ligne
        with pytest.raises(IPCError, match="Lecture stdout : ligne de 6000 octets"):
            await asyncio.wait_for(call, timeout=2)
        assert channel._partial == b"", "rien n'est gardé d'une ligne écartée"

        proc.emit(b"y" * 100 + b"\n")  # la fin de la ligne, écartée elle aussi
        following = _start(channel)
        await _settle()
        proc.answer(1, value="mine")
        assert (await following).data["value"] == "mine"


async def an_overlong_line_arriving_whole_fails_the_pending_requests():
    async with _direct(timeout=5, max_output_size=1024, max_concurrency=2) as (
        proc,
        channel,
    ):
        calls = [_start(channel), _start(channel)]
        await _settle()

        proc.emit(b"x" * 6000 + b"\n")

        for call in calls:
            with pytest.raises(IPCError, match="Lecture stdout : ligne de 6000"):
                await asyncio.wait_for(call, timeout=2)


async def the_read_limit_is_the_length_of_the_line_without_its_newline():
    async with _direct(timeout=5, max_output_size=1024) as (proc, channel):
        limit = channel._read_limit
        call = _start(channel)
        await _settle()

        proc.emit(b"x" * limit)  # pile la limite, sans fin de ligne : gardé
        await _settle()
        assert not call.done()
        assert len(channel._partial) == limit

        proc.emit(b"x")  # un octet de plus : ce ne peut plus être une réponse
        with pytest.raises(IPCError, match=f"ligne de {limit + 1} octets"):
            await asyncio.wait_for(call, timeout=2)


async def a_line_at_the_read_limit_is_judged_as_a_response():
    """Entière et pile à la limite : jugée comme réponse (ici, trop volumineuse)."""
    async with _direct(timeout=5, max_output_size=1024) as (proc, channel):
        limit = channel._read_limit
        call = _start(channel)
        await _settle()

        proc.emit(b"x" * limit + b"\n")

        with pytest.raises(IPCError, match="trop volumineuse"):
            await asyncio.wait_for(call, timeout=2)


async def a_response_over_the_size_limit_fails_only_its_own_request():
    async with _direct(timeout=5, max_output_size=1024, max_concurrency=2) as (
        proc,
        channel,
    ):
        big, other = _start(channel, "big"), _start(channel, "other")
        await _settle()

        proc.answer(0, blob="x" * 2000)  # > 1024, mais sous la limite de lecture
        with pytest.raises(IPCError, match="trop volumineuse"):
            await asyncio.wait_for(big, timeout=2)
        assert not other.done()
        proc.answer(1)
        await other


async def a_forged_line_cannot_resolve_a_pending_request():
    async with _direct(timeout=5) as (proc, channel):
        call = _start(channel)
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
        assert channel._stray == 1

        proc.answer(0, value="real")
        assert (await call).data["value"] == "real"


async def a_flood_of_stray_lines_fails_the_pending_requests():
    async with _direct(timeout=5, max_concurrency=2) as (proc, channel):
        calls = [_start(channel), _start(channel)]
        await _settle()

        proc.emit(b"junk\n" * MAX_STRAY_LINES)

        for call in calls:
            with pytest.raises(IPCError, match="parasites"):
                await asyncio.wait_for(call, timeout=2)


async def a_line_too_deep_to_parse_is_just_a_stray_line():
    """`[[[[…` lève RecursionError dans le décodeur JSON, pas ValueError."""
    async with _direct(timeout=10) as (proc, channel):
        call = _start(channel)
        await _settle()
        depth = 200_000

        await proc.pump(b"[" * depth + b"]" * depth + b"\n")
        await _until(lambda: channel._stray == 1)
        assert not call.done()

        proc.answer(0, value="real")
        assert (await call).data["value"] == "real"


# ── Scénarios : délais ──────────────────────────────────────────────────────


async def a_timeout_fails_only_its_own_request():
    async with _direct(timeout=0.15, max_concurrency=2) as (proc, channel):
        loop = asyncio.get_running_loop()
        started = loop.time()
        lost = _start(channel, "lost")
        await _settle()
        await asyncio.sleep(0.1)
        kept = _start(channel, "kept")
        await _settle()

        with pytest.raises(IPCTimeoutError, match="Pas de réponse dans 0.15s"):
            await _within(lost)
        assert loop.time() - started >= 0.15 - ipc._TIMER_SLACK - 0.001
        assert not kept.done(), "son échéance à elle est plus tard"

        proc.answer(1, value="ok")
        assert (await kept).data["value"] == "ok"
        assert channel._pending == {} and channel._deadlines == {}


async def a_late_response_is_ignored_and_not_counted_as_stray():
    async with _direct(timeout=0.05, max_concurrency=2) as (proc, channel):
        with pytest.raises(IPCTimeoutError):
            await _within(channel.call("slow", {}))

        channel._timeout = 5
        following = _start(channel, "next")
        await _settle()
        proc.answer(0, value="too late")  # authentique, plus attendue
        proc.answer(1, value="mine")

        assert (await following).data["value"] == "mine"
        assert channel._stray == 0


async def one_timer_watches_the_whole_channel():
    """Un minuteur par canal, pas un par appel : il n'est armé qu'une fois."""
    async with _direct(timeout=30) as (proc, channel):
        armed = []
        original = channel._arm_watchdog

        def spy(loop, when):
            armed.append(when)
            original(loop, when)

        channel._arm_watchdog = spy
        for index in range(25):
            call = _start(channel)
            await _settle()
            proc.answer(index)
            await call

        assert len(armed) == 1
        assert channel._watchdog is not None, "ni annulé ni réarmé entre deux appels"
        assert channel._deadlines == {}


async def the_watchdog_stops_when_the_channel_is_idle():
    async with _direct(timeout=0.05) as (proc, channel):
        call = _start(channel)
        await _settle()
        proc.answer(0)
        await call
        assert channel._watchdog is not None

        await _until(lambda: channel._watchdog is None)  # s'est déclenché à vide
        assert channel._watchdog_at == float("inf")

        with pytest.raises(IPCTimeoutError):  # et la requête suivante le réarme
            await asyncio.wait_for(channel.call("lost", {}), timeout=2)


async def a_shorter_timeout_rearms_the_watchdog_earlier():
    async with _direct(timeout=30, max_concurrency=2) as (proc, channel):
        slow = _start(channel, "slow")
        await _settle()
        far = channel._watchdog

        channel._timeout = 0.05
        with pytest.raises(IPCTimeoutError):
            await asyncio.wait_for(channel.call("fast", {}), timeout=2)

        assert far.cancelled(), "l'ancien minuteur ne reste pas programmé"
        assert not slow.done(), "son échéance reste à 30 s"
        assert channel._watchdog is not None, "réarmé pour la requête qui reste"
        proc.answer(0)
        await slow


async def an_infinite_timeout_never_arms_the_watchdog():
    async with _direct(timeout=float("inf")) as (proc, channel):
        call = _start(channel)
        await _settle()
        assert channel._watchdog is None
        proc.answer(0)
        await call


async def a_cancelled_call_frees_its_slot_and_its_deadline():
    async with _direct(timeout=30) as (proc, channel):
        call = _start(channel)
        await _settle()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert channel._pending == {} and channel._deadlines == {}

        following = _start(channel)
        await _settle()
        proc.answer(0, value="trop tard")  # réponse de l'appel annulé : ignorée
        proc.answer(1, value="mine")
        assert (await following).data["value"] == "mine"
        assert channel._stray == 0


# ── Scénarios : fin du worker, fermeture ────────────────────────────────────


async def eof_fails_every_pending_request():
    async with _direct(timeout=5, max_concurrency=3) as (proc, channel):
        calls = [_start(channel) for _ in range(3)]
        await _settle()

        proc.close_stdout()

        for call in calls:
            with pytest.raises(IPCProcessDead, match="EOF"):
                await asyncio.wait_for(call, timeout=2)


async def a_call_after_eof_fails_at_once():
    async with _direct(timeout=30) as (proc, channel):
        proc.close_stdout()
        await _until(lambda: channel._eof)

        with pytest.raises(IPCProcessDead, match="EOF"):
            await asyncio.wait_for(channel.call("work", {}), timeout=2)
        assert channel._pending == {}


async def eof_behind_stashed_bytes_is_still_seen():
    async with _direct(timeout=30) as (proc, channel):
        proc.emit(b"junk\n")
        await _settle()
        assert channel._paused is True  # lecture suspendue : EOF pas encore vu
        proc.close_stdout()
        await _settle()
        assert channel._eof is False

        with pytest.raises(IPCProcessDead, match="EOF"):
            await asyncio.wait_for(channel.call("work", {}), timeout=2)


async def close_fails_pending_requests_and_releases_the_pipe():
    async with _direct(timeout=5, max_concurrency=2) as (proc, channel):
        calls = [_start(channel), _start(channel)]
        await _settle()
        watchdog = channel._watchdog

        await channel.close()

        for call in calls:
            with pytest.raises(IPCProcessDead, match="fermé"):
                await asyncio.wait_for(call, timeout=2)
        assert channel._pending == {}
        assert channel._watchdog is None and watchdog.cancelled()
        await _until(lambda: proc.read_pipe.closed)

        await channel.close()  # idempotent


async def a_request_that_cannot_be_written_times_out():
    """
    Le worker ne lit plus son stdin : `drain()` n'aboutit jamais. L'attente
    d'écriture était hors de tout délai — l'appel ne rendait jamais la main et
    le worker bloqué n'était jamais recyclé.
    """
    async with _direct(timeout=0.15) as (proc, channel):
        proc.unsent = 4096
        proc.stdin.drain = asyncio.Event().wait  # ne rend jamais la main
        loop = asyncio.get_running_loop()
        started = loop.time()

        with pytest.raises(IPCTimeoutError, match="Pas de réponse dans 0.15s"):
            await _within(channel.call("work", {}))

        assert loop.time() - started >= 0.14
        assert channel._pending == {} and channel._deadlines == {}


async def a_slow_write_and_its_response_share_one_deadline():
    async with _direct(timeout=0.5) as (proc, channel):

        async def slow_drain() -> None:
            await asyncio.sleep(0.4)

        proc.unsent = 4096
        proc.stdin.drain = slow_drain
        loop = asyncio.get_running_loop()
        started = loop.time()

        with pytest.raises(IPCTimeoutError):
            await _within(channel.call("work", {}))

        # 0,5 s en tout — et non 0,4 s d'écriture PUIS 0,5 s d'attente.
        assert 0.49 <= loop.time() - started < 0.8


async def a_call_queued_behind_a_closed_channel_fails_as_dead():
    async with _direct(timeout=5) as (proc, channel):
        first, queued = _start(channel), _start(channel)  # série : la 2e attend
        await _settle()
        assert len(proc.requests) == 1

        await channel.close()

        for call in (first, queued):
            with pytest.raises(IPCProcessDead, match="fermé"):
                await _within(call)
        with pytest.raises(IPCProcessDead, match="fermé"):
            await channel.call("work", {})
        assert len(proc.requests) == 1, "rien n'est écrit sur un canal fermé"


async def a_call_queued_when_the_worker_dies_fails_as_dead():
    async with _direct(timeout=5) as (proc, channel):
        first, queued = _start(channel), _start(channel)
        await _settle()

        proc.returncode = -9  # le worker meurt pendant que la 2e attend son tour
        proc.close_stdout()

        with pytest.raises(IPCProcessDead, match="EOF"):
            await _within(first)
        with pytest.raises(IPCProcessDead, match="mort"):
            await _within(queued)
        assert len(proc.requests) == 1


async def a_call_after_the_worker_closed_its_stdout_writes_nothing():
    async with _direct(timeout=5) as (proc, channel):
        proc.close_stdout()
        await _until(lambda: channel._eof)

        with pytest.raises(IPCProcessDead, match="EOF"):
            await channel.call("work", {})
        assert proc.requests == []


async def a_write_refused_by_the_transport_is_a_dead_worker():
    """uvloop lève RuntimeError en écrivant sur un transport fermé."""
    async with _direct(timeout=5) as (proc, channel):

        def refused(data: bytes) -> None:
            raise RuntimeError("unable to perform operation; the handler is closed")

        proc.stdin.write = refused

        with pytest.raises(IPCProcessDead, match="Écriture stdin impossible"):
            await channel.call("work", {})
        assert channel._pending == {}


async def close_drops_what_the_worker_never_read():
    """
    `StreamWriter.close()` attend que le tampon d'écriture se vide, donc que le
    worker lise. Fermer le canal d'un worker bloqué ne se terminait jamais.
    """
    async with _direct(timeout=5) as (proc, channel):
        aborted = asyncio.Event()
        proc.unsent = 300_000
        proc.stdin.transport.abort = aborted.set
        proc.stdin.wait_closed = aborted.wait  # ne finit qu'une fois le reste jeté

        await _within(channel.close(), 2)

        assert aborted.is_set()


async def close_does_not_abort_a_drained_pipe():
    async with _direct(timeout=5) as (proc, channel):
        await channel.close()

        proc.stdin.close.assert_called_once()
        proc.stdin.transport.abort.assert_not_called()


async def a_failure_set_while_writing_is_not_left_unretrieved():
    """
    Le worker meurt pendant l'écriture de la requête : l'EOF pose un échec sur
    le futur, puis `drain()` lève. Le futur n'est jamais attendu — son exception
    doit être récupérée, sinon asyncio journalise « never retrieved ».
    """
    async with _direct(timeout=5) as (proc, channel):

        async def dying_drain() -> None:
            channel._feed_eof()
            raise BrokenPipeError("pipe fermé")

        proc.stdin.drain = dying_drain
        loop = asyncio.get_running_loop()
        reported: list[dict] = []
        loop.set_exception_handler(lambda _loop, context: reported.append(context))

        async def attempt() -> str:
            # L'exception meurt avec ce cadre : sa trace retiendrait le futur,
            # et rien ne serait journalisé avant la fin du test.
            try:
                await channel.call("work", {})
            except IPCProcessDead as exc:
                return str(exc)
            return "aucune erreur"

        try:
            assert "Écriture stdin impossible" in await attempt()
            gc.collect()
            await _settle()
        finally:
            loop.set_exception_handler(None)

        assert reported == []
        assert channel._pending == {}


async def an_error_while_reading_fails_the_pending_requests():
    """Jamais une lecture qui échoue en silence (bug du canal, pas du worker)."""
    async with _direct(timeout=30) as (proc, channel):
        call = _start(channel)
        await _settle()

        def broken(raw: bytes) -> None:
            raise RuntimeError("bug")

        channel._on_line = broken
        proc.emit(b"anything\n")

        with pytest.raises(IPCError, match="Lecture stdout : bug"):
            await asyncio.wait_for(call, timeout=2)


SCENARIOS = [
    out_of_order_responses_reach_their_own_caller,
    default_is_strictly_serial,
    ping_is_not_queued_behind_a_running_call,
    the_stamps_stay_inside_the_channel,
    request_ids_are_a_counter_per_channel,
    a_response_split_across_reads,
    two_responses_in_one_read,
    a_response_followed_by_the_start_of_the_next,
    a_large_response_arrives_in_many_reads,
    what_follows_the_last_awaited_response_waits_for_the_next_call,
    stray_lines_written_between_calls_count_against_the_next_call,
    a_flood_written_between_calls_fails_the_next_call_only,
    reading_stops_while_no_call_is_waiting,
    an_overlong_line_fails_the_pending_requests_and_the_channel_survives,
    an_overlong_line_arriving_whole_fails_the_pending_requests,
    the_read_limit_is_the_length_of_the_line_without_its_newline,
    a_line_at_the_read_limit_is_judged_as_a_response,
    a_response_over_the_size_limit_fails_only_its_own_request,
    a_forged_line_cannot_resolve_a_pending_request,
    a_flood_of_stray_lines_fails_the_pending_requests,
    a_line_too_deep_to_parse_is_just_a_stray_line,
    a_timeout_fails_only_its_own_request,
    a_late_response_is_ignored_and_not_counted_as_stray,
    one_timer_watches_the_whole_channel,
    the_watchdog_stops_when_the_channel_is_idle,
    a_shorter_timeout_rearms_the_watchdog_earlier,
    an_infinite_timeout_never_arms_the_watchdog,
    a_cancelled_call_frees_its_slot_and_its_deadline,
    eof_fails_every_pending_request,
    a_call_after_eof_fails_at_once,
    eof_behind_stashed_bytes_is_still_seen,
    close_fails_pending_requests_and_releases_the_pipe,
    a_request_that_cannot_be_written_times_out,
    a_slow_write_and_its_response_share_one_deadline,
    a_call_queued_behind_a_closed_channel_fails_as_dead,
    a_call_queued_when_the_worker_dies_fails_as_dead,
    a_call_after_the_worker_closed_its_stdout_writes_nothing,
    a_write_refused_by_the_transport_is_a_dead_worker,
    close_drops_what_the_worker_never_read,
    close_does_not_abort_a_drained_pipe,
    a_failure_set_while_writing_is_not_left_unretrieved,
    an_error_while_reading_fails_the_pending_requests,
]


def _scenario_id(scenario) -> str:
    return scenario.__name__


# Aucun scénario ne dure plus de quelques secondes : au-delà c'est un blocage,
# qui doit faire échouer le test plutôt que suspendre toute la suite.
SCENARIO_BUDGET = 60.0


@pytest.mark.parametrize("scenario", SCENARIOS, ids=_scenario_id)
async def test_direct_reading_on_asyncio(scenario):
    await asyncio.wait_for(scenario(), timeout=SCENARIO_BUDGET)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=_scenario_id)
def test_direct_reading_on_uvloop(scenario):
    uvloop = pytest.importorskip("uvloop")

    async def bounded() -> None:
        await asyncio.wait_for(scenario(), timeout=SCENARIO_BUDGET)

    uvloop.run(bounded())


def test_every_scenario_is_listed():
    """Un scénario écrit mais oublié dans SCENARIOS ne tournerait jamais."""
    defined = {
        name
        for name, value in list(globals().items())
        if inspect.iscoroutinefunction(value)
        and not name.startswith(("_", "test_"))
        and value.__module__ == __name__
    }
    assert defined == {scenario.__name__ for scenario in SCENARIOS}


# ── Lecture tirée : la même ligne illégale ──────────────────────────────────


def test_a_line_too_deep_to_parse_is_a_stray_line_in_pull_mode_too():
    """
    `_on_line` sert les deux modes de lecture. En lecture tirée l'exception
    remontait à l'appelant sous la forme d'un RecursionError.
    """
    channel = IPCChannel(MagicMock(returncode=None), timeout=5)
    depth = 200_000

    channel._on_line(b"[" * depth + b"]" * depth + b"\n")

    assert channel._stray == 1


async def test_the_stamps_stay_inside_the_channel_in_pull_mode_too():
    channel = IPCChannel(MagicMock(returncode=None), timeout=5, token="T")
    future = asyncio.get_running_loop().create_future()
    channel._pending["1"] = future

    channel._on_line(b'{"status": "ok", "n": 1, "ipc_id": "1", "ipc_token": "T"}\n')

    assert future.result().data == {"status": "ok", "n": 1}


@pytest.mark.parametrize(
    "line, accepted",
    [
        (b'{"status": "ok", "ipc_id": "1", "ipc_token": "T"}\n', True),
        (b'  {"status": "ok", "ipc_id": "1", "ipc_token": "T"}  \r\n', True),
        (b'{"status": "ok", "ipc_id": "1", "ipc_token": "T"} trailing\n', False),
        (b'{"status": "ok", "ipc_id": "1", "ipc_token": "T"}{"a": 1}\n', False),
        (b'{"status": "ok", "ipc_id": "1", "ipc_token": "X"}\n', False),
        (b'{"status": "ok", "ipc_id": "2", "ipc_token": "T"}\n', False),
        (b'{"status": "ok", "ipc_id": 1, "ipc_token": "T"}\n', False),
        (b'["1", "T"]\n', False),
        (b"\n", False),
        (b"\xff\xfe\n", False),
    ],
)
async def test_what_counts_as_a_response(line, accepted):
    """Un document JSON, seul sur sa ligne, avec le jeton et un ipc_id attendu."""
    channel = IPCChannel(MagicMock(returncode=None), timeout=5, token="T")
    future = asyncio.get_running_loop().create_future()
    channel._pending["1"] = future

    channel._on_line(line)

    assert future.done() is accepted
    assert ("1" in channel._pending) is not accepted


# ── Bout en bout : vrai worker ──────────────────────────────────────────────


PLUGIN = """
import asyncio

class Plugin:
    async def handle(self, action, payload):
        if action == "sleep":
            await asyncio.sleep(payload["s"])
            return {"status": "ok", "n": payload.get("n")}
        if action == "echo":
            return {"status": "ok", "payload": payload}
        if action == "set":
            return {"status": "ok", "v": {1, 2}}
        return {"status": "ok"}
"""


BLOCKING_PLUGIN = """
import time

class Plugin:
    async def handle(self, action, payload):
        if action == "block":
            time.sleep(600)  # bloque la boucle du worker : il ne lit plus stdin
        return {"status": "ok", "payload": payload}
"""


def _make_plugin(tmp_path: Path, source: str = PLUGIN) -> Path:
    plugin_dir = tmp_path / "direct_plugin"
    (plugin_dir / "src").mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(
        "name: direct_plugin\nversion: 1.0.0\nexecution_mode: sandboxed\n"
        'permissions:\n  - resource: "*"\n    actions: ["*"]\n    effect: allow\n'
    )
    (plugin_dir / "src" / "main.py").write_text(source)
    return plugin_dir


@contextlib.asynccontextmanager
async def _worker(plugin_dir: Path, **kwargs):
    kwargs.setdefault("timeout", 20)
    proc, channel = await open_worker_channel(
        sys.executable,
        str(WORKER),
        str(plugin_dir),
        cwd=str(plugin_dir),
        env={**os.environ, "LOG_LEVEL": "ERROR"},
        **kwargs,
    )
    channel.started = []  # tâches lancées par `_start`
    try:
        yield proc, channel
    finally:
        await channel.close()
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        for task in channel.started:
            task.cancel()
        await asyncio.gather(*channel.started, return_exceptions=True)


async def _real_worker_round_trips(plugin_dir: Path) -> None:
    async with _worker(plugin_dir, max_concurrency=8) as (proc, channel):
        assert proc.stdout is None, "stdout appartient au canal"
        assert channel._transport is not None

        assert (await channel.call("ping", {})).data["pong"] is True
        for n in range(50):
            assert (await channel.call("echo", {"n": n})).data["payload"] == {"n": n}

        big = "x" * 300_000  # réponse en plusieurs lectures
        assert (await channel.call("echo", {"d": big})).data["payload"]["d"] == big

        started = time.perf_counter()
        results = await asyncio.gather(
            *[channel.call("sleep", {"s": 0.3, "n": n}) for n in range(8)]
        )
        assert [r.data["n"] for r in results] == list(range(8))
        assert time.perf_counter() - started < 2.0, "8 x 0,3 s de front"

        channel._timeout = 0.2
        with pytest.raises(IPCTimeoutError):
            await channel.call("sleep", {"s": 5})
        channel._timeout = 20
        assert (await channel.call("ping", {})).success


async def test_a_real_worker_on_asyncio(tmp_path):
    await _real_worker_round_trips(_make_plugin(tmp_path))


def test_a_real_worker_on_uvloop(tmp_path):
    uvloop = pytest.importorskip("uvloop")
    uvloop.run(_real_worker_round_trips(_make_plugin(tmp_path)))


async def test_the_death_of_the_worker_fails_the_calls_in_flight(tmp_path):
    async with _worker(_make_plugin(tmp_path)) as (proc, channel):
        await channel.call("ping", {})
        call = _start(channel, "sleep", {"s": 30})
        await asyncio.sleep(0.2)

        proc.kill()

        with pytest.raises(IPCProcessDead, match="EOF"):
            await asyncio.wait_for(call, timeout=5)
        await proc.wait()
        with pytest.raises(IPCProcessDead, match="mort"):
            await channel.call("ping", {})


async def test_an_unserialisable_result_is_an_immediate_error(tmp_path):
    """
    Avant : la réponse de repli du worker ne portait ni ipc_id ni jeton, le
    kernel l'écartait comme ligne parasite, l'appelant attendait tout son délai
    (30 s par défaut) et le worker était recyclé — pour un `set` dans le résultat.
    """
    async with _worker(_make_plugin(tmp_path), timeout=20) as (proc, channel):
        started = time.perf_counter()

        response = await channel.call("set", {})

        assert time.perf_counter() - started < 10
        assert response.success is False
        assert response.data["code"] == "serialization_error"
        assert channel._stray == 0
        assert (await channel.call("ping", {})).success, "le worker est intact"


async def test_a_large_response_survives_the_shutdown_that_follows_it(tmp_path):
    """
    Le worker sortait avec la fin de la réponse encore dans son tampon de
    sortie : l'appelant recevait « EOF » pour un handler qui avait terminé.
    """
    async with _worker(_make_plugin(tmp_path), max_concurrency=2) as (proc, channel):
        await channel.call("ping", {})
        big = "x" * 400_000  # ~6 fois la capacité du pipe

        echo = _start(channel, "echo", {"d": big})
        stop = _start(channel, "shutdown")

        assert (await _within(echo, 20)).data["payload"]["d"] == big
        assert (await _within(stop, 20)).data["msg"] == "shutdown"
        assert await asyncio.wait_for(proc.wait(), timeout=10) == 0


async def _a_worker_that_stopped_reading() -> None:
    """Un process qui ne lit JAMAIS son stdin, comme un worker bloqué."""
    proc, channel = await open_worker_channel(
        sys.executable, "-c", "import time; time.sleep(120)", timeout=0.5
    )
    try:
        started = time.monotonic()
        # La requête ne tient pas dans le pipe : son écriture ne finira jamais.
        with pytest.raises(IPCTimeoutError):
            await asyncio.wait_for(
                channel.call("work", {"d": "x" * 400_000}), timeout=10
            )
        assert time.monotonic() - started < 5
        assert proc.stdin.transport.get_write_buffer_size() > 0

        # Fermer le canal n'attend pas que ce worker se remette à lire.
        await asyncio.wait_for(channel.close(), timeout=5)
    finally:
        proc.kill()
        await proc.wait()


async def test_a_worker_that_stopped_reading_on_asyncio():
    await _a_worker_that_stopped_reading()


def test_a_worker_that_stopped_reading_on_uvloop():
    uvloop = pytest.importorskip("uvloop")
    uvloop.run(_a_worker_that_stopped_reading())


def _open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="/proc requis")
async def test_opening_and_closing_channels_leaks_no_descriptor(tmp_path):
    plugin_dir = _make_plugin(tmp_path)

    async def cycle() -> None:
        async with _worker(plugin_dir) as (_proc, channel):
            await channel.call("ping", {})

    await cycle()  # ce que la boucle ouvre une fois pour toutes
    await asyncio.sleep(0.05)
    before = _open_fds()

    for _ in range(4):
        await cycle()

    await _until(lambda: _open_fds() <= before)


# ── open_worker_channel : échecs ────────────────────────────────────────────


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="/proc requis")
async def test_a_failed_spawn_leaks_no_descriptor(tmp_path):
    before = _open_fds()

    for _ in range(5):
        with pytest.raises(OSError):
            await open_worker_channel(str(tmp_path / "does-not-exist"))

    assert _open_fds() == before


async def test_a_worker_whose_reader_cannot_be_attached_is_killed(monkeypatch):
    spawned = []
    real_spawn = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        spawned.append(process)
        return process

    async def failing(self, pipe) -> None:
        raise RuntimeError("pas de lecteur")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    monkeypatch.setattr(IPCChannel, "attach_reader", failing)

    with pytest.raises(RuntimeError, match="pas de lecteur"):
        await open_worker_channel(sys.executable, "-c", "import time; time.sleep(60)")

    (process,) = spawned
    try:
        assert await asyncio.wait_for(process.wait(), timeout=5) == -signal.SIGKILL
    finally:
        if process.returncode is None:
            process.kill()


async def test_without_direct_reading_the_channel_pulls_from_the_process(
    tmp_path, monkeypatch
):
    """Repli de Windows : stdout reste celui du Process, lu à la demande."""
    monkeypatch.setattr(ipc, "_DIRECT_READING", False)

    async with _worker(_make_plugin(tmp_path)) as (proc, channel):
        assert channel._transport is None
        assert proc.stdout is not None

        assert (await channel.call("ping", {})).data["pong"] is True
        assert (await channel.call("echo", {"n": 1})).data["payload"] == {"n": 1}
        assert (
            channel._watchdog is None
        ), "le chien de garde est celui de la lecture directe"


# ── Manager : le canal se ferme avec le process ─────────────────────────────


@pytest.fixture
def manager(tmp_path):
    manifest = MagicMock()
    manifest.name = "p"
    manifest.plugin_dir = tmp_path
    manifest.resources.max_disk_mb = 10
    manifest.resources.max_memory_mb = 128
    manifest.resources.timeout_seconds = 5
    manifest.env = {}
    manifest.runtime.health_check.enabled = False
    config = SandboxConfig(restart_delay=0.01, max_restarts=2)
    mgr = SandboxProcessManager(manifest, MagicMock(), config=config)
    mgr._process = MagicMock(returncode=0)
    mgr._channel = MagicMock(close=AsyncMock())
    return mgr


async def test_a_real_worker_is_restarted_on_a_fresh_channel(tmp_path):
    """Chemin de production complet : démarrage, appel, mort du worker, relance."""
    from xcore.kernel.security.validation import ManifestValidator

    manifest, _, _ = ManifestValidator().load_and_validate(_make_plugin(tmp_path))
    mgr = SandboxProcessManager(
        manifest=manifest,
        ctx=MagicMock(),
        config=SandboxConfig(restart_delay=0.05, max_restarts=3),
    )
    await mgr.start()
    try:
        first_channel, first_pid = mgr._channel, mgr._process.pid
        assert first_channel._transport is not None, "lecture directe en production"
        # Le résultat est celui du plugin, rien d'autre : ni ipc_id ni jeton.
        assert await mgr.call("echo", {"n": 1}) == {"status": "ok", "payload": {"n": 1}}

        mgr._process.kill()
        await _until(
            lambda: mgr.state == ProcessState.RUNNING and mgr._process.pid != first_pid,
            timeout=20,
        )

        assert mgr._channel is not first_channel
        assert first_channel._transport.is_closing(), "l'ancien pipe est rendu"
        assert (await mgr.call("echo", {"n": 2}))["payload"] == {"n": 2}
    finally:
        await mgr.stop()
    assert mgr._channel._transport.is_closing()


async def test_a_stuck_worker_with_unsent_bytes_is_still_replaced(tmp_path):
    """
    Régression évitée : fermer le canal AVANT de tuer le worker, c'était attendre
    qu'il vide son stdin. Un worker bloqué ne le fait jamais — la relance ne
    partait pas, l'état restait `restarting` et aucun appelant ne rendait la main.
    """
    from xcore.kernel.security.validation import ManifestValidator

    plugin_dir = _make_plugin(tmp_path, BLOCKING_PLUGIN)
    manifest, _, _ = ManifestValidator().load_and_validate(plugin_dir)
    manifest.resources.timeout_seconds = 1
    manifest.runtime.health_check.enabled = False
    mgr = SandboxProcessManager(
        manifest=manifest,
        ctx=MagicMock(),
        config=SandboxConfig(restart_delay=0.05, max_restarts=3),
    )

    async def attempt(action: str, payload: dict):
        try:
            return await mgr.call(action, payload)
        except Exception as exc:
            return exc

    await mgr.start()
    try:
        first_pid = mgr._process.pid
        blocked = asyncio.create_task(attempt("block", {}))
        await asyncio.sleep(0.2)
        # Derrière l'appel bloqué, une requête qui ne tient pas dans le pipe.
        queued = asyncio.create_task(attempt("echo", {"d": "x" * 300_000}))

        await _until(
            lambda: mgr.state == ProcessState.RUNNING and mgr._process.pid != first_pid,
            timeout=20,
        )

        assert isinstance(await _within(blocked, 10), IPCTimeoutError)
        assert isinstance(await _within(queued, 10), IPCError)
        assert (await mgr.call("echo", {"n": 1}))["payload"] == {"n": 1}
    finally:
        await asyncio.wait_for(mgr.stop(), timeout=10)


async def test_the_worker_is_killed_before_its_channel_is_closed(manager):
    order = []
    manager._process = MagicMock(returncode=None, wait=AsyncMock(return_value=0))
    manager._process.terminate.side_effect = lambda: order.append("terminate")
    manager._channel.close.side_effect = lambda: order.append("close")

    await manager._kill()

    assert order == ["terminate", "close"]


async def test_killing_a_dead_process_still_closes_its_channel(manager):
    await manager._kill()

    manager._channel.close.assert_awaited_once()


async def test_stop_closes_the_channel_once(manager):
    manager._state = ProcessState.RUNNING

    await manager.stop()

    manager._channel.close.assert_awaited_once()


async def test_a_restart_closes_the_channel_it_replaces(manager):
    """
    Le canal possède le pipe de stdout : remplacé sans être fermé, son
    descripteur restait ouvert jusqu'au ramasse-miettes.
    """
    previous = manager._channel
    manager._state = ProcessState.RUNNING
    manager._ping_check = AsyncMock()

    async def respawn() -> None:
        assert previous.close.await_count == 1, "fermé AVANT la relance"
        manager._channel = MagicMock(close=AsyncMock())

    manager._spawn = respawn
    await manager._handle_crash()

    assert manager.state == ProcessState.RUNNING
    assert manager._channel is not previous
    manager._channel.close.assert_not_awaited()
    for task in (manager._watch_task, manager._stderr_task):
        task.cancel()
