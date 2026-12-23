"""Serveur IPC du worker sandbox (`worker._IPCServer`).

Le worker sert chaque requête depuis `data_received`, au moment où le pipe la
livre, au lieu d'une boucle `await reader.readline()`. Ces tests pilotent le
protocole directement — octets en entrée, réponses en sortie — pour couvrir ce
qu'un `StreamReader` faisait à sa place : découpage en lignes, lignes à cheval
sur plusieurs lectures, ligne trop longue, arrêt.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from xcore.kernel.sandbox import worker

TOKEN = "tok"


# ── Doublures ───────────────────────────────────────────────────────────────


class _Out:
    """Transport de sortie : garde les réponses écrites, décodées."""

    def __init__(self) -> None:
        self.lines: list[dict] = []
        # Octets « pas encore partis » : chaque consultation en retire `drain`.
        self.buffered = 0
        self.drain = 0
        self.polls = 0

    def write(self, data: bytes) -> None:
        assert data.endswith(b"\n"), "une réponse = une ligne"
        self.lines.append(json.loads(data))

    def get_write_buffer_size(self) -> int:
        self.polls += 1
        size = self.buffered
        self.buffered = max(0, size - self.drain)
        return size


class _In:
    """Transport d'entrée : compte les suspensions de lecture."""

    def __init__(self) -> None:
        self.paused = 0

    def pause_reading(self) -> None:
        self.paused += 1


class _Plugin:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.gates: dict[int, asyncio.Event] = {}

    def gate(self, n: int) -> asyncio.Event:
        return self.gates.setdefault(n, asyncio.Event())

    async def handle(self, action, payload):
        self.calls.append((action, payload))
        if action == "wait":
            await self.gate(payload["n"]).wait()
            return {"status": "ok", "n": payload["n"]}
        if action == "boom":
            raise RuntimeError("boom")
        if action == "denied":
            raise PermissionError("hors du dossier du plugin")
        if action == "scalar":
            return 42
        if action == "set":
            return {"status": "ok", "v": {1, 2}}
        if action == "forge":
            return {"status": "ok", "ipc_id": "evil", "ipc_token": "evil"}
        if action == "keep":
            self.kept = {"status": "ok", "n": 1}
            return self.kept
        if action == "spy":
            self.spy = _SpyDict(status="ok")
            return self.spy
        return {"status": "ok", "echo": payload}


class _SpyDict(dict):
    """Un résultat qui note tout ce qu'on écrit dedans."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.written: list[tuple] = []

    def __setitem__(self, key, value) -> None:
        self.written.append((key, value))
        super().__setitem__(key, value)


def _req(action: str, payload=None, n: int = 1) -> bytes:
    return (
        json.dumps(
            {
                "action": action,
                "payload": {} if payload is None else payload,
                "trace_context": {},
                "ipc_id": f"id{n}",
                "ipc_token": TOKEN,
            }
        ).encode()
        + b"\n"
    )


@pytest.fixture(autouse=True)
def _no_real_cpu_limit(monkeypatch):
    """
    Les handlers de ce module tournent DANS le process pytest : le budget CPU du
    worker doit y être inactif, sinon `_arm_cpu_budget` poserait une vraie limite
    RLIMIT_CPU sur pytest lui-même (un autre test qui laisserait le budget activé
    dans les globales du module suffisait). Les tests du réarmement utilisent la
    fixture `cpu`, qui remplace le module `resource`.
    """
    monkeypatch.setattr(worker, "_cpu_budget_s", 0)
    monkeypatch.setattr(worker, "_cpu_lifetime_s", 0)
    monkeypatch.setattr(worker, "_cpu_armed", None)


@pytest.fixture
async def server():
    srv = worker._IPCServer(
        _Plugin(), asyncio.get_running_loop(), worker._DEFAULT_IPC_LIMIT
    )
    srv.out = _Out()
    srv.inp = _In()
    srv.attach_output(srv.out)
    srv.connection_made(srv.inp)
    return srv


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _ids(server) -> list:
    return [line["ipc_id"] for line in server.out.lines]


# ── Découpage en lignes ─────────────────────────────────────────────────────


async def test_one_read_one_request(server):
    server.data_received(_req("work", {"a": 1}))

    assert server.out.lines == [
        {"status": "ok", "echo": {"a": 1}, "ipc_id": "id1", "ipc_token": TOKEN}
    ]
    # Le handler n'a jamais attendu : la réponse est partie sans qu'aucune tâche
    # ne soit planifiée sur la boucle.
    assert server._in_flight == set()


async def test_a_request_delivered_byte_by_byte(server):
    for byte in _req("work", {"a": 1}):
        assert server.out.lines == []
        server.data_received(bytes([byte]))

    assert _ids(server) == ["id1"]
    assert server._partial == b""


async def test_several_requests_in_one_read(server):
    server.data_received(b"".join(_req("work", {"n": n}, n) for n in (1, 2, 3)))

    assert _ids(server) == ["id1", "id2", "id3"]
    assert [call[1] for call in server._plugin.calls] == [{"n": 1}, {"n": 2}, {"n": 3}]


@pytest.mark.parametrize("cut", [1, 7, 40, -2, -1])
async def test_requests_spanning_two_reads(server, cut):
    first, second, third = (_req("work", {"n": n}, n) for n in (1, 2, 3))

    server.data_received(first + second[:cut])
    assert _ids(server) == ["id1"]
    server.data_received(second[cut:] + third)

    assert _ids(server) == ["id1", "id2", "id3"]
    assert server._partial == b""


# ── Ligne trop longue ───────────────────────────────────────────────────────


# Limite réduite pour ces tests : plus longue qu'une requête légale (~100 octets).
SMALL_LIMIT = 256


async def test_an_overlong_line_is_skipped_then_the_next_request_is_served(server):
    server._limit = SMALL_LIMIT

    server.data_received(b"x" * 300)  # pas encore de fin de ligne
    assert server._skipping is True
    assert server._partial == b"", "rien n'est gardé d'une ligne écartée"
    server.data_received(b"y" * 5000)  # la suite est écartée aussi
    server.data_received(b"zzz\n" + _req("ping"))

    assert server._skipping is False
    assert server.out.lines == [
        {"status": "ok", "pong": True, "ipc_id": "id1", "ipc_token": TOKEN}
    ]
    assert server._plugin.calls == []


async def test_an_overlong_line_arriving_whole_is_skipped(server):
    server._limit = SMALL_LIMIT

    server.data_received(b"x" * 300 + b"\n" + _req("ping"))

    assert _ids(server) == ["id1"], "seule la requête légale reçoit une réponse"


@pytest.mark.parametrize("pieces", [1, 2])
async def test_the_limit_is_the_length_of_the_line_without_its_newline(server, pieces):
    request = _req("work", {"d": "x" * 50})
    parts = [request] if pieces == 1 else [request[:-1], request[-1:]]

    server._limit = len(request) - 1  # pile la taille de la ligne : acceptée
    for part in parts:
        server.data_received(part)
    assert _ids(server) == ["id1"]

    server._limit = len(request) - 2  # un octet de moins : écartée
    for part in parts:
        server.data_received(part)
    assert _ids(server) == ["id1"]
    assert len(server._plugin.calls) == 1


# ── Lignes qui ne sont pas des requêtes ─────────────────────────────────────


async def test_blank_lines_are_ignored(server):
    server.data_received(b"\n   \n\r\n\t\n" + _req("work"))

    assert _ids(server) == ["id1"]


async def test_a_request_wrapped_in_whitespace_is_served(server):
    server.data_received(b"  " + _req("work")[:-1] + b" \t\r\n")

    assert _ids(server) == ["id1"]


async def test_invalid_json_is_answered_with_a_json_error(server):
    server.data_received(b"{nope\n" + _req("work"))

    error, served = server.out.lines
    assert error["code"] == "json_error"
    assert error["msg"].startswith("JSON invalide")
    assert (error["ipc_id"], error["ipc_token"]) == (None, None)
    assert served["ipc_id"] == "id1"


async def test_a_document_followed_by_garbage_is_a_json_error(server):
    server.data_received(_req("work")[:-1] + b' {"again": 1}\n')

    assert [line.get("code") for line in server.out.lines] == ["json_error"]
    assert server._plugin.calls == []


async def test_a_document_too_deep_to_parse_is_a_json_error(server):
    """
    `[[[[…` sur 200 000 niveaux lève RecursionError, pas ValueError : sans
    rattrapage l'exception sortait de la lecture et la requête restait sans
    réponse.
    """
    depth = 200_000
    server.data_received(b"[" * depth + b"]" * depth + b"\n" + _req("work"))

    error, served = server.out.lines
    assert error["code"] == "json_error"
    assert served["ipc_id"] == "id1"


@pytest.mark.parametrize("line", [b"[1, 2]\n", b"42\n", b'"x"\n', b"null\n"])
async def test_json_that_is_not_an_object_is_a_handler_error(server, line):
    server.data_received(line)

    (error,) = server.out.lines
    assert error["code"] == "handler_error"
    assert (error["ipc_id"], error["ipc_token"]) == (None, None)
    assert server._plugin.calls == []


async def test_a_line_that_fails_unexpectedly_does_not_lose_the_next_ones(server):
    original = server._on_line
    seen = []

    def flaky(line: bytes) -> None:
        seen.append(line)
        if len(seen) == 1:
            raise RuntimeError("bug du worker")
        original(line)

    server._on_line = flaky
    server.data_received(_req("work", n=1) + _req("work", n=2))

    assert _ids(server) == ["id2"]


# ── Handlers ────────────────────────────────────────────────────────────────


async def test_ping_is_answered_while_a_handler_waits(server):
    server.data_received(_req("wait", {"n": 1}, 1))
    assert server.out.lines == []
    assert len(server._in_flight) == 1

    server.data_received(_req("ping", n=2))
    assert server.out.lines == [
        {"status": "ok", "pong": True, "ipc_id": "id2", "ipc_token": TOKEN}
    ]

    server._plugin.gate(1).set()
    await _settle()
    assert _ids(server) == ["id2", "id1"]
    assert server._in_flight == set()


async def test_handlers_answer_in_the_order_they_finish(server):
    server.data_received(_req("wait", {"n": 1}, 1) + _req("wait", {"n": 2}, 2))
    assert len(server._in_flight) == 2

    server._plugin.gate(2).set()
    await _settle()
    server._plugin.gate(1).set()
    await _settle()

    assert _ids(server) == ["id2", "id1"]


async def test_handler_failures_become_error_responses(server):
    server.data_received(_req("boom", n=1) + _req("denied", n=2) + _req("scalar", n=3))

    boom, denied, scalar = server.out.lines
    assert (boom["code"], boom["msg"], boom["ipc_id"]) == (
        "handler_error",
        "boom",
        "id1",
    )
    assert (denied["code"], denied["ipc_id"]) == ("filesystem_denied", "id2")
    assert scalar == {
        "status": "ok",
        "result": 42,
        "ipc_id": "id3",
        "ipc_token": TOKEN,
    }


async def test_an_unserialisable_result_is_answered_to_its_own_request(server):
    """
    La réponse de repli doit porter l'ipc_id et le jeton de la requête : sans
    eux le kernel la prend pour une ligne parasite et l'appelant attend tout son
    délai (voir `test_sandbox_ipc_direct.py` pour le bout en bout).
    """
    server.data_received(_req("set"))

    assert server.out.lines == [
        {
            "status": "error",
            "msg": "réponse non sérialisable",
            "code": "serialization_error",
            "ipc_id": "id1",
            "ipc_token": TOKEN,
        }
    ]


async def test_a_plugin_cannot_choose_the_stamps_of_its_response(server):
    server.data_received(_req("forge"))

    (response,) = server.out.lines
    assert (response["ipc_id"], response["ipc_token"]) == ("id1", TOKEN)


async def test_the_token_never_reaches_an_object_the_plugin_keeps(server):
    """
    Le jeton du canal authentifie les réponses : le plugin ne doit pas le
    connaître. La réponse était estampillée DANS le dict retourné par le
    handler — il suffisait au plugin d'en garder la référence.
    """
    server.data_received(_req("keep"))

    (response,) = server.out.lines
    assert (response["ipc_id"], response["ipc_token"]) == ("id1", TOKEN)
    assert server._plugin.kept == {"status": "ok", "n": 1}


async def test_a_dict_subclass_cannot_capture_the_token(server):
    server.data_received(_req("spy"))

    (response,) = server.out.lines
    assert (response["status"], response["ipc_token"]) == ("ok", TOKEN)
    assert server._plugin.spy.written == []
    assert "ipc_token" not in server._plugin.spy


async def test_the_cpu_budget_is_armed_once_per_handler(server, monkeypatch):
    armed = []
    monkeypatch.setattr(worker, "_arm_cpu_budget", lambda: armed.append(1))

    server.data_received(_req("work", n=1) + _req("ping", n=2) + _req("work", n=3))

    assert len(armed) == 2, "un armement par handler, aucun pour un ping"


# ── Arrêt ───────────────────────────────────────────────────────────────────


async def test_shutdown_is_answered_after_the_running_handlers(server):
    server.data_received(_req("wait", {"n": 1}, 1))
    server.data_received(_req("shutdown", n=2))

    assert server.stopped.done()
    assert server.inp.paused == 1, "plus rien n'est lu sur stdin"
    assert server.out.lines == [], "shutdown attend la fin du handler en cours"

    server.data_received(_req("work", n=3))  # arrivée après l'arrêt : pas servie
    server._plugin.gate(1).set()
    await server.finish()

    assert server.out.lines == [
        {"status": "ok", "n": 1, "ipc_id": "id1", "ipc_token": TOKEN},
        {"status": "ok", "msg": "shutdown", "ipc_id": "id2", "ipc_token": TOKEN},
    ]
    assert [call[0] for call in server._plugin.calls] == ["wait"]


async def test_a_request_behind_shutdown_in_the_same_read_is_not_served(server):
    server.data_received(_req("shutdown", n=1) + _req("work", n=2))
    await server.finish()

    assert _ids(server) == ["id1"]
    assert server._plugin.calls == []


async def test_recycling_stops_serving(server, monkeypatch):
    monkeypatch.setattr(worker, "_needs_recycle", lambda: True)

    server.data_received(_req("work", n=1) + _req("work", n=2))

    assert server.recycle is True
    assert server.stopped.done()
    assert _ids(server) == ["id1"], "la requête suivante est laissée au prochain worker"
    await server.finish()
    assert _ids(server) == [
        "id1"
    ], "aucune réponse `shutdown` : personne ne l'a demandé"


async def test_no_recycling_while_the_cpu_ceiling_is_far(server):
    server.data_received(_req("work", n=1) + _req("work", n=2))

    assert server.recycle is False
    assert not server.stopped.done()
    assert _ids(server) == ["id1", "id2"]


async def test_finish_waits_for_the_responses_to_leave(server):
    """
    Une grosse réponse dépasse la capacité du pipe : sa fin attend dans le
    tampon du transport. Sortir sans attendre la tronquait, et l'appelant
    recevait « EOF » pour un handler qui avait terminé.
    """
    server.data_received(_req("shutdown"))
    server.out.buffered, server.out.drain = 300_000, 100_000

    await server.finish()

    assert server.out.buffered == 0
    assert server.out.polls == 4, "consulté jusqu'à ce que tout soit parti"
    assert _ids(server) == ["id1"]


async def test_finish_gives_up_on_an_output_nobody_reads(server, monkeypatch):
    monkeypatch.setattr(worker, "_FLUSH_TIMEOUT_S", 0.05)
    server.out.buffered = 300_000  # ne se vide jamais : le kernel ne lit plus
    loop = asyncio.get_running_loop()
    started = loop.time()

    await asyncio.wait_for(server.finish(), timeout=5)

    assert 0.04 <= loop.time() - started < 2.0
    assert server.out.buffered == 300_000


async def test_finish_does_not_wait_when_everything_is_sent(server):
    await server.finish()

    assert server.out.polls == 1


async def test_end_of_input_stops_the_server(server):
    assert server.eof_received() is False, "le transport peut se fermer"
    assert server.stopped.done()

    server.connection_lost(None)  # sans effet de plus
    server.data_received(_req("work"))
    assert server.out.lines == []
    assert server.inp.paused == 1


# ── Réarmement du budget CPU ────────────────────────────────────────────────


class _FakeResource:
    RLIMIT_CPU = 0
    RLIM_INFINITY = -1

    def __init__(self, hard: int) -> None:
        self.hard = hard
        self.get_calls = 0
        self.set_calls: list[tuple[int, int]] = []

    def getrlimit(self, _which):
        self.get_calls += 1
        return (self.RLIM_INFINITY, self.hard)

    def setrlimit(self, _which, limits) -> None:
        self.set_calls.append(limits)


@pytest.fixture
def cpu(monkeypatch):
    """Budget de 10 s, appels système simulés, CPU consommé piloté par le test."""
    fake = _FakeResource(hard=3600)
    clock = {"consumed": 0.0}
    monkeypatch.setattr(worker, "_resource", fake)
    monkeypatch.setattr(worker, "_cpu_budget_s", 10)
    monkeypatch.setattr(worker, "_cpu_armed", None)
    monkeypatch.setattr(worker, "_cpu_consumed", lambda: clock["consumed"])
    fake.clock = clock
    return fake


def test_the_limit_is_only_set_when_it_changes(cpu):
    """
    RLIMIT_CPU se compte en secondes entières : dans une même seconde de CPU
    toutes les requêtes obtiennent la même limite, l'appel système est inutile.
    """
    for consumed in (0.0, 0.2, 0.7, 0.999):
        cpu.clock["consumed"] = consumed
        worker._arm_cpu_budget()

    assert cpu.set_calls == [(11, 3600)]
    assert cpu.get_calls == 1, "la limite dure n'est lue qu'une fois"


def test_the_limit_follows_the_cpu_consumed(cpu):
    for consumed in (0.5, 1.0, 1.9, 2.0, 7.3):
        cpu.clock["consumed"] = consumed
        worker._arm_cpu_budget()

    assert cpu.set_calls == [(11, 3600), (12, 3600), (13, 3600), (18, 3600)]
    assert cpu.get_calls == 1


def test_the_soft_limit_never_exceeds_the_hard_one(cpu):
    cpu.hard = 15
    cpu.clock["consumed"] = 9.0

    worker._arm_cpu_budget()

    assert cpu.set_calls == [(15, 15)]


def test_an_explicit_hard_limit_is_installed_and_kept(cpu):
    worker._arm_cpu_budget(hard=120)  # premier armement, au démarrage du worker
    cpu.clock["consumed"] = 3.0
    worker._arm_cpu_budget()  # puis une requête

    assert cpu.set_calls == [(11, 120), (14, 120)]
    assert cpu.get_calls == 0, "la limite dure posée est connue, pas relue"


def test_without_a_hard_limit_the_soft_one_is_not_capped(cpu):
    cpu.hard = cpu.RLIM_INFINITY
    cpu.clock["consumed"] = 100.0

    worker._arm_cpu_budget()

    assert cpu.set_calls == [(111, cpu.RLIM_INFINITY)]


def test_a_failed_arming_is_retried_on_the_next_request(cpu, monkeypatch):
    calls = []

    def failing(_which, limits):
        calls.append(limits)
        raise OSError("refusé")

    monkeypatch.setattr(cpu, "setrlimit", failing)
    worker._arm_cpu_budget()
    worker._arm_cpu_budget()

    assert len(calls) == 2, "un échec ne doit pas passer pour une limite en place"
    assert worker._cpu_armed is None


def test_no_budget_means_no_system_call(cpu, monkeypatch):
    monkeypatch.setattr(worker, "_cpu_budget_s", 0)

    worker._arm_cpu_budget()

    assert cpu.set_calls == [] and cpu.get_calls == 0
